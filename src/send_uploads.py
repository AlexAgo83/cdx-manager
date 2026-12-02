"""Local attachment storage for remote-control messages."""

import errno
import json
import os
import re
import stat
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .errors import CdxError
from .fs_utils import atomic_write
from .tray_logics import _repository_root

MAX_UPLOAD_BYTES = 20_000_000
UPLOAD_ENV = "CDX_SEND_UPLOAD_DIR"
UPLOAD_CONFIG = "send-uploads.json"
SYSTEM_TEMP_DIRS = (Path("/tmp"), Path("/var/tmp")) if os.name == "posix" else ()


def _upload_directory(value, cwd):
    try:
        if value.splitlines() != [value]:
            raise ValueError("expected a nonempty directory path on one line")
        directory = (Path(cwd) / Path(value).expanduser()).resolve()
        if str(directory).splitlines() != [str(directory)]:
            raise ValueError("resolved directory path must be on one line")
        return directory
    except (OSError, RuntimeError, ValueError) as error:
        raise CdxError(f"Invalid send upload directory: {error}") from error


def configure_uploads(base_dir, value, cwd):
    directory = _upload_directory(value, cwd)
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write(Path(base_dir) / UPLOAD_CONFIG, json.dumps(str(directory)) + "\n", mode=0o600)
    except OSError as error:
        raise CdxError(f"Cannot configure send uploads: {error}") from error
    return str(directory)


def _configured_directory(base_dir, env, cwd):
    value = env.get(UPLOAD_ENV)
    if not value:
        try:
            value = json.loads((Path(base_dir) / UPLOAD_CONFIG).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise CdxError("No send upload directory configured. Run cdx config send-uploads <dir> "
                           f"or set {UPLOAD_ENV}.") from None
        except (OSError, ValueError) as error:
            raise CdxError(f"Cannot read send upload configuration: {error}") from error
        if not isinstance(value, str):
            raise CdxError("Invalid send upload configuration. Run cdx config send-uploads <dir>.")
    return _upload_directory(value, cwd)


def _source_path(value, cwd, roots):
    source = cwd / Path(value).expanduser()
    path = Path(os.path.abspath(source))
    for root, resolved in roots:
        if path.is_relative_to(root):
            target = resolved / path.relative_to(root)
            if ".." in source.parts:
                # Check components that normalization could erase.
                if source.resolve(strict=True) != target or any(
                    parent.is_symlink() for parent in source.parents if parent != root and parent not in root.parents
                ):
                    raise CdxError(f"cdx send: symlinks are not allowed in attachment paths: {value!r}.")
            return target
    raise CdxError(f"cdx send: attachment is outside the working tree and temporary directories: {value!r}.")


def _open_source(path):
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        # Pin each parent while opening the next one so directory swaps cannot redirect the read.
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(path.anchor, dir_flags)
        try:
            for name in path.parts[1:-1]:
                child = os.open(name, dir_flags, dir_fd=directory)
                os.close(directory)
                directory = child
            return os.open(path.name, flags | os.O_NOFOLLOW, dir_fd=directory)
        finally:
            os.close(directory)

    before = path.lstat()
    if path.resolve(strict=True) != path or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(errno.ELOOP, "symbolic link in attachment path", path)
    if not stat.S_ISREG(before.st_mode):
        raise OSError(errno.EINVAL, "expected a regular file", path)
    fd = os.open(path, flags)
    try:
        if not os.path.samestat(before, os.fstat(fd)) or path.resolve(strict=True) != path:
            raise OSError(errno.EINVAL, "attachment path changed while opening", path)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_source(path, value):
    fd = _open_source(path)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise CdxError(f"cdx send: attachment must be a regular file: {value!r}.")
        if info.st_size <= MAX_UPLOAD_BYTES:
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(MAX_UPLOAD_BYTES + 1)
            if len(data) <= MAX_UPLOAD_BYTES:
                return data
    finally:
        os.close(fd)
    raise CdxError(f"cdx send: attachment exceeds 20 MB: {value!r}.")


def _safe_name(name):
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", name).strip("._-") or "file"
    stem, suffix = os.path.splitext(safe)
    return stem[:180] + suffix[:20]


def store_uploads(paths, base_dir, env, cwd):
    upload_dir = _configured_directory(base_dir, env, cwd)
    day_dir = upload_dir / datetime.now(timezone.utc).date().isoformat()
    stored = []
    try:
        cwd = Path(cwd).resolve(strict=True)
        working_tree = Path(_repository_root(cwd) or cwd)
        roots = [(working_tree, working_tree)]
        for root in (Path(tempfile.gettempdir()), *SYSTEM_TEMP_DIRS):
            resolved = root.resolve()
            if resolved.parent != resolved:
                roots.extend(((root, resolved), (resolved, resolved)))

        for value in paths:
            try:
                source = _source_path(value, cwd, roots)
                data = _read_source(source, value)
            except (OSError, RuntimeError, ValueError) as error:
                raise CdxError(f"cdx send: cannot read attachment {value!r}; "
                               f"expected a regular file without symlinks ({error}).") from error
            day_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if day_dir.resolve() != day_dir:
                raise CdxError(f"cdx send: upload day directory must not be a symlink: {str(day_dir)!r}.")
            target = day_dir / f"{uuid.uuid4().hex}_{_safe_name(source.name)}"
            atomic_write(target, data, mode=0o600)
            stored.append(target)
    except BaseException as error:
        for target in stored:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        if isinstance(error, (OSError, RuntimeError, ValueError)):
            raise CdxError(f"cdx send: cannot store attachments in {str(day_dir)!r}: {error}") from error
        raise
    return [str(path) for path in stored]
