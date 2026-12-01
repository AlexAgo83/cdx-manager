import io
import json
import multiprocessing
from contextlib import contextmanager
from datetime import timezone
from unittest import mock

import pytest
from test_quota_provenance_py import QuotaClock

from src.cli import main
from src.errors import CdxError
from src.run_registry import _registry_lock
from src.session_service import create_session_service


def _status(service, *args, **options):
    stdout = io.StringIO()
    assert main(["status", "--json", *args], {
        "service": service, "stdout": stdout, "stderr": io.StringIO(),
        "env": {"CDX_DISABLE_UPDATE_CHECK": "1"}, **options,
    }) == 0
    return json.loads(stdout.getvalue())


def _measurement(remaining):
    return {"remaining_5h_pct": remaining, "updated_at": QuotaClock.now(timezone.utc).isoformat()}


def _status_caller(base_dir, entered, waiting, release, result, probe_count, fails):
    def probe(_session):
        with probe_count.get_lock():
            probe_count.value += 1
        entered.set()
        if not release.wait(15):
            raise RuntimeError("Test did not release probe")
        return {"_quota_error": "quota_read_failed"} if fails else _measurement(74)

    @contextmanager
    def notify_on_wait(*args, **kwargs):
        if kwargs["timeout_seconds"] == 60:
            waiting.set()
        with _registry_lock(*args, **kwargs):
            yield

    service = create_session_service({"base_dir": base_dir, "fetchCodexRateLimits": probe})
    with mock.patch("src.session_status.datetime", QuotaClock), mock.patch("src.commands.status._registry_lock", notify_on_wait):
        result.put(_status(service, "work", "--fresh")["session"])


@pytest.mark.parametrize("fails", [False, True])
def test_status_fresh_concurrent_callers_use_one_probe(tmp_path, fails):
    service = create_session_service({"base_dir": str(tmp_path)})
    service["create_session"]("work", "codex")
    ctx = multiprocessing.get_context("spawn")
    entered, waiting, release = ctx.Event(), ctx.Event(), ctx.Event()
    results = ctx.Queue()
    count = ctx.Value("i", 0)
    args = (str(tmp_path), entered, waiting, release, results, count, fails)
    first, second = [ctx.Process(target=_status_caller, args=args) for _ in range(2)]
    started = []
    try:
        first.start()
        started.append(first)
        assert entered.wait(15)
        second.start()
        started.append(second)
        assert waiting.wait(15)
        release.set()
        rows = [results.get(timeout=15), results.get(timeout=15)]
        for caller in started:
            caller.join(timeout=15)
            assert caller.exitcode == 0
    finally:
        release.set()
        for caller in started:
            if caller.is_alive():
                caller.terminate()
            caller.join(timeout=5)
        results.close()
        results.join_thread()

    assert count.value == 1
    assert [row["quota_fresh"] for row in rows] == [not fails, not fails]
    if not fails:
        assert [row["available_pct"] for row in rows] == [74, 74]


def test_status_fresh_rereads_when_lock_wait_times_out(tmp_path, monkeypatch):
    service = create_session_service({"base_dir": str(tmp_path)})
    service["create_session"]("work", "codex")
    monkeypatch.setattr("src.session_status.datetime", QuotaClock)
    waits = []

    def lock(_path, *, timeout_seconds, label):
        waits.append(timeout_seconds)
        if timeout_seconds == 60:
            service["record_status"]("work", _measurement(42))
        raise CdxError("Quota refresh lock was busy", 75)

    monkeypatch.setattr("src.commands.status._registry_lock", lock)
    row = _status(service, "work", "--fresh")["session"]
    assert waits == [0, 60]
    assert row["quota_fresh"] is True
    assert row["available_pct"] == 42


def test_status_fresh_probes_only_stale_supported_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr("src.session_status.datetime", QuotaClock)
    codex = mock.Mock(return_value=_measurement(71))
    claude = mock.Mock(return_value=_measurement(64))
    service = create_session_service({"base_dir": str(tmp_path), "fetchCodexRateLimits": codex})
    for name, provider in (("current", "codex"), ("old", "codex"), ("claude", "claude"), ("local", "ollama"), ("agy", "antigravity")):
        service["create_session"](name, provider)
    service["record_status"]("current", _measurement(45))
    service["record_status"]("old", {"updated_at": "2026-11-06T09:48:00Z", "remaining_5h_pct": 90})
    monkeypatch.setattr("src.claude_refresh.bounded_claude_quota_probe", claude)
    payload = _status(service, "--fresh", "--timeout", "120")
    rows = {row["session_name"]: row for row in payload["rows"]}
    assert rows["current"]["available_pct"] == 45
    assert rows["old"]["available_pct"] == 71
    assert rows["claude"]["available_pct"] == 64
    assert rows["local"]["quota_fresh"] is None
    assert rows["agy"]["quota_fresh"] is False
    assert [call.args[0]["name"] for call in codex.call_args_list] == ["old"]
    assert [call.args[0]["name"] for call in claude.call_args_list] == ["claude"]
    assert claude.call_args.kwargs["timeout"] == 60


def test_select_excludes_stale_capacity_even_without_a_fresh_alternative(tmp_path, monkeypatch):
    monkeypatch.setattr("src.session_status.datetime", QuotaClock)
    service = create_session_service({"base_dir": str(tmp_path)})
    service["create_session"]("a-stale", "codex")
    service["record_status"]("a-stale", {
        **_measurement(100), "quota_windows": {"5h": {"observed_at": "2026-11-06T09:48:00Z"}},
    })
    service["create_session"]("z-fresh", "codex")
    service["record_status"]("z-fresh", _measurement(40))

    def select(expected_code):
        stdout = io.StringIO()
        assert main(["select", "--provider", "codex", "--json"], {
            "service": service, "stdout": stdout, "stderr": io.StringIO(),
        }) == expected_code
        return json.loads(stdout.getvalue())

    assert select(0)["session"] == "z-fresh"
    service["remove_session"]("z-fresh")
    result = select(1)
    assert result["error"]["code"] == "no_suitable_session"
    assert result["rejected"] == [{
        "session": "a-stale",
        "provider": "codex",
        "code": "quota_fresh",
        "reason": "5h measurement is 12 min old",
        "quota_reason": "5h measurement is 12 min old",
    }]
