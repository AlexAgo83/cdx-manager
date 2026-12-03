import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import call, patch

from cli_test_support import CliTestBase

from src.cli import main
from src.errors import CdxError
from src.session_service import create_session_service
from src.session_store import create_session_store


class VisionCommandTests(CliTestBase):
    def setUp(self):
        super().setUp()
        self.base_dir = self.make_temp_dir()
        self.service_options = {
            "base_dir": self.base_dir,
            "env": {"CODEX_HOME": str(Path(self.base_dir) / "global-codex")},
        }
        self.service = create_session_service(self.service_options)
        for name, provider in (("primary", "claude"), ("backup", "codex"), ("last-resort", "codex")):
            self.service["create_session"](name, provider)
        self.live = set()
        self.remaining = {}
        control_patch = patch("src.remote_control.request", side_effect=self.request)
        self.control = control_patch.start()
        self.addCleanup(control_patch.stop)
        self.service["get_status_row"] = self.read_usage

    def request(self, base_dir, name, op, *args, **kwargs):
        self.assertEqual(base_dir, self.base_dir)
        if name not in self.live:
            raise CdxError(f"No control endpoint for {name}.")
        return {"ok": True}

    def read_usage(self, name):
        remaining = self.remaining.get(name)
        return {
            "remaining_5h_pct": remaining,
            "quota_fresh": remaining is not None,
            "quota_windows": {
                "5h": {"availability": "measured" if remaining is not None else "unavailable"},
                "weekly": {"availability": "unavailable"},
            },
        }

    def cli(self, *args):
        io = self.make_io()
        code = main(list(args), {
            **io,
            "service": self.service,
            "refreshClaudeSessionStatus": lambda _session: None,
            "checkLogicsManagerForUpdate": lambda *args, **kwargs: None,
        })
        self.assertEqual(io["stderr"].getvalue(), "")
        return code, io["stdout"].getvalue()

    def vision_json(self, *args, exit_code=0):
        code, stdout = self.cli("vision", *args, "--json")
        self.assertEqual(code, exit_code)
        return json.loads(stdout)

    def configure(self):
        self.vision_json("--set", "primary")
        self.vision_json("--fallback", "backup,last-resort")
        self.control.reset_mock()

    def test_set_clear_and_ordered_fallback_persist(self):
        default = self.vision_json()
        self.assertEqual((default["holder"], default["fallback"], default["target"]), (None, [], None))
        self.assertEqual(self.vision_json("--set", "primary")["holder"], "primary")
        self.assertEqual(self.vision_json("--fallback", "last-resort, backup,last-resort")["fallback"], ["last-resort", "backup"])
        self.assertEqual(self.vision_json("--set", "backup")["holder"], "backup")
        cleared = self.vision_json("--clear")
        expected = {"holder": None, "fallback": ["last-resort", "backup"]}
        self.assertEqual({key: cleared[key] for key in expected}, expected)
        state_path = Path(self.base_dir) / "state" / "vision" / "role.json"
        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), expected)

        self.service = create_session_service(self.service_options)
        status = self.vision_json("--status")
        self.assertEqual({key: status[key] for key in expected}, expected)
        self.assertEqual(self.vision_json("--fallback", "")["fallback"], [])

    def test_set_notifies_only_a_changed_live_holder(self):
        self.live.add("primary")
        self.vision_json("--set", "primary")
        self.vision_json("--set", "primary")
        self.vision_json("--set", "backup")
        status_calls = [args for args in self.control.call_args_list if args.args[2] == "status"]
        send_calls = [args.args for args in self.control.call_args_list if args.args[2] == "send"]
        self.assertEqual(status_calls, [call(self.base_dir, "primary", "status"), call(self.base_dir, "backup", "status")])
        self.assertEqual(len(send_calls), 1)
        self.assertEqual(send_calls[0][:3], (self.base_dir, "primary", "send"))
        self.assertTrue(send_calls[0][3].startswith("You are now Vision:"))

    def test_set_preserves_holder_if_notice_fails(self):
        self.control.side_effect = [{"ok": True}, CdxError("Endpoint closed before delivery.")]
        result = self.vision_json("--set", "primary")
        self.assertEqual(result["holder"], "primary")
        self.assertEqual(result["warnings"][0]["code"], "vision_notice_failed")
        self.assertEqual(self.vision_json("--set", "primary")["warnings"], [])
        self.assertEqual(self.control.call_count, 2)

    def test_resolve_prefers_live_holder(self):
        self.configure()
        self.live.update(("primary", "backup"))
        self.remaining.update(primary=50, backup=75)
        self.assertEqual(self.cli("vision", "--resolve"), (0, "primary\n"))
        self.control.assert_called_once_with(self.base_dir, "primary", "status")
        status = self.vision_json("--status")
        self.assertEqual(status["target"], "primary")
        self.assertEqual(status["candidates"], [{"session": "primary", "reason": "available"}])

    def test_resolve_skips_dead_holder_and_preserves_fallback_order(self):
        self.configure()
        self.live.update(("backup", "last-resort"))
        self.remaining.update(backup=25, **{"last-resort": 75})
        result = self.vision_json("--resolve")
        self.assertEqual(result["target"], "backup")
        self.assertEqual(result["candidates"], [
            {"session": "primary", "reason": "endpoint_unavailable"},
            {"session": "backup", "reason": "available"},
        ])
        self.vision_json("--clear")
        self.assertEqual(self.cli("vision", "--resolve"), (0, "backup\n"))

    def test_resolve_skips_exhausted_sessions(self):
        self.configure()
        self.live.update(("primary", "backup", "last-resort"))
        self.remaining.update(primary=0, backup=0, **{"last-resort": 1})
        result = self.vision_json("--resolve")
        self.assertEqual(result["target"], "last-resort")
        self.assertEqual([item["reason"] for item in result["candidates"]], ["out_of_usage", "out_of_usage", "available"])

    def test_resolve_accepts_unknown_usage_and_says_so(self):
        self.configure()
        self.live.add("primary")
        result = self.vision_json("--resolve")
        self.assertEqual(result["target"], "primary")
        self.assertEqual(result["candidates"], [{"session": "primary", "reason": "usage_unknown"}])
        self.assertIn("primary: usage unknown", self.cli("vision")[1])

    def test_resolve_recognizes_current_provider_block_without_percentages(self):
        self.configure()
        self.live.update(("primary", "backup"))
        blocked = {
            **self.read_usage("primary"),
            "rate_limit_reached": "workspace_owner_credits_depleted",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self.service["get_status_row"] = lambda name: blocked if name == "primary" else self.read_usage(name)
        result = self.vision_json("--resolve")
        self.assertEqual(result["target"], "backup")
        self.assertEqual(result["candidates"][0]["reason"], "out_of_usage")

    def test_resolve_treats_the_entire_row_as_unknown_if_one_window_is_stale(self):
        self.configure()
        self.live.add("primary")
        depleted = {
            "remaining_5h_pct": 0,
            "remaining_week_pct": 0,
            "quota_fresh": False,
            "quota_windows": {
                "5h": {"availability": "stale"},
                "weekly": {"availability": "measured"},
            },
        }
        self.service["get_status_row"] = lambda _name: depleted
        result = self.vision_json("--resolve")
        self.assertEqual(result["target"], "primary")
        self.assertEqual(result["candidates"][0]["reason"], "usage_unknown")

    def test_resolve_reports_every_candidate_when_nobody_qualifies(self):
        self.configure()
        self.live.add("backup")
        self.remaining["backup"] = 0
        self.assertEqual(self.cli("vision", "--resolve"), (1, ""))
        result = self.vision_json("--resolve", exit_code=1)
        self.assertEqual((result["ok"], result["action"], result["target"]), (False, "vision", None))
        self.assertEqual(result["error"]["code"], "no_vision_target")
        self.assertEqual(result["candidates"], [
            {"session": "primary", "reason": "endpoint_unavailable"},
            {"session": "backup", "reason": "out_of_usage"},
            {"session": "last-resort", "reason": "endpoint_unavailable"},
        ])
        self.assertIsNone(self.vision_json()["target"])

    def test_send_vision_resolves_to_the_holder_case_insensitively(self):
        self.configure()
        self.live.update(("primary", "backup"))
        code, stdout = self.cli("send", "ViSiOn", "Check this run", "--json")
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual(result["resolved_session"], "primary")
        self.assertEqual(result["message"], "Message queued for primary.")
        self.assertEqual(self.control.call_args_list, [
            call(self.base_dir, "primary", "status"),
            call(self.base_dir, "primary", "send", "Check this run", pid=None, sender=None),
        ])

    def test_send_vision_status_and_interrupt_use_the_first_available_fallback(self):
        self.configure()
        self.live.update(("backup", "last-resort"))
        self.assertEqual(self.cli("send", "vision", "--status"), (0, "Status of backup.\n"))
        self.control.reset_mock()
        self.assertEqual(self.cli("send", "vision", "--pid", "123", "--interrupt"), (0, "Interrupt sent to backup.\n"))
        self.assertEqual(self.control.call_args_list, [
            call(self.base_dir, "primary", "status"),
            call(self.base_dir, "backup", "status"),
            call(self.base_dir, "backup", "interrupt", pid=123),
        ])

    def test_send_vision_can_attach_files(self):
        self.configure()
        self.live.add("primary")
        stored = [str(Path(self.base_dir) / "stored.txt")]
        with patch("src.send_uploads.store_uploads", return_value=stored) as upload:
            code, stdout = self.cli("send", "vision", "--file", "report.txt", "Review this", "--json")
        self.assertEqual(code, 0)
        result = json.loads(stdout)
        self.assertEqual((result["resolved_session"], result["files"]), ("primary", stored))
        self.assertEqual(upload.call_args.args[0], ["report.txt"])
        self.control.assert_called_with(self.base_dir, "primary", "send", f"Review this\n{stored[0]}", pid=None, sender=None)

    def test_send_vision_reports_how_to_configure_a_missing_target(self):
        with self.assertRaisesRegex(CdxError, "No Vision session.*cdx vision --set") as error:
            self.cli("send", "vision", "Check this run")
        self.assertEqual(error.exception.code, "no_vision_target")
        self.control.assert_not_called()

    def test_send_vision_prefers_a_real_session_named_vision(self):
        self.configure()
        store = create_session_store(self.base_dir)
        self.assertTrue(store["add_session"]({"name": "vision", "provider": "codex"})["ok"])
        self.live.add("primary")
        with self.assertRaisesRegex(CdxError, "No control endpoint for vision"):
            self.cli("send", "vision", "Check this run")
        self.control.assert_called_once_with(self.base_dir, "vision", "send", "Check this run", pid=None, sender=None)
        self.live.add("vision")
        code, stdout = self.cli("send", "VISION", "--status", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["resolved_session"], "vision")

    def test_status_and_listing_show_configured_holder_without_endpoint_probe(self):
        self.configure()
        self.service = create_session_service(self.service_options)
        for args in ((), ("status", "--cached"), ("status", "--cached", "backup"), ("status", "--small", "--cached")):
            self.assertIn("Vision: primary\n", self.cli(*args)[1])
        for args in ((), ("status", "--cached"), ("status", "--cached", "backup")):
            self.assertEqual(json.loads(self.cli(*args, "--json")[1])["vision"], "primary")
        self.control.assert_not_called()
