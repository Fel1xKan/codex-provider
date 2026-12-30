from __future__ import annotations

import errno
import json
import os
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lib.common.constants import DEFAULT_FILE_MODE, SECRET_FILE_MODE
from lib.common.errors import SwitchError

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None


def chmod_if_supported(path: Path, mode: int) -> None:
    if os.name == "posix":
        with suppress(OSError):
            path.chmod(mode)


_LIBRARY_PATH_ENV_PAIRS: tuple[tuple[str, str], ...] = (
    ("LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG"),
    ("DYLD_LIBRARY_PATH", "DYLD_LIBRARY_PATH_ORIG"),
    ("DYLD_FALLBACK_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH_ORIG"),
    ("LIBPATH", "LIBPATH_ORIG"),
)


def _is_meipass_entry(entry: str, meipass_norm: str) -> bool:
    if not entry:
        return False
    norm = os.path.normcase(os.path.normpath(entry))
    return norm == meipass_norm or norm.startswith(meipass_norm + os.sep)


def sanitize_subprocess_env(
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Restore dynamic library search paths when running inside PyInstaller.

    PyInstaller's one-file bootloader prepends ``sys._MEIPASS`` to
    ``LD_LIBRARY_PATH`` (and saves the pre-launch value in
    ``LD_LIBRARY_PATH_ORIG``). External binaries spawned by ``xpx`` (such as
    ``agy`` and its ``bash`` subshells) must not inherit ``_MEIPASS`` or they
    can fail with GLIBC version mismatches against bundled shared libraries.
    """
    cleaned = dict(os.environ if env is None else env)
    meipass = getattr(sys, "_MEIPASS", None)
    frozen = bool(getattr(sys, "frozen", False) or meipass)
    if not frozen:
        return cleaned

    meipass_norm = os.path.normcase(os.path.normpath(str(meipass))) if meipass else None

    for var, orig_var in _LIBRARY_PATH_ENV_PAIRS:
        if orig_var in cleaned:
            orig_val = cleaned.pop(orig_var)
            if orig_val:
                cleaned[var] = orig_val
            else:
                cleaned.pop(var, None)
        elif var in cleaned:
            if meipass_norm:
                kept = [
                    p
                    for p in cleaned[var].split(os.pathsep)
                    if p and not _is_meipass_entry(p, meipass_norm)
                ]
                if kept:
                    cleaned[var] = os.pathsep.join(kept)
                else:
                    cleaned.pop(var, None)
            else:
                cleaned.pop(var, None)

    if meipass_norm:
        ssl_cert_file = cleaned.get("SSL_CERT_FILE")
        if ssl_cert_file and _is_meipass_entry(ssl_cert_file, meipass_norm):
            cleaned.pop("SSL_CERT_FILE", None)

    return cleaned


def ensure_private_dir(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
        chmod_if_supported(path, 0o700)
    except OSError as exc:
        raise SwitchError(f"unable to create private directory {path}: {exc}") from exc


def fsync_directory(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


@dataclass(frozen=True)
class FileSnapshot:
    exists: bool
    payload: bytes | None
    mode: int | None


@dataclass(frozen=True)
class FileChange:
    path: Path
    payload: bytes | None
    secret: bool = False


def snapshot_file(path: Path) -> FileSnapshot:
    try:
        if not path.exists():
            return FileSnapshot(False, None, None)
        return FileSnapshot(True, path.read_bytes(), path.stat().st_mode & 0o777)
    except OSError as exc:
        raise SwitchError(f"unable to snapshot {path}: {exc}") from exc


def restore_file_snapshot(path: Path, snapshot: FileSnapshot) -> None:
    if snapshot.exists:
        atomic_write_bytes(
            path,
            snapshot.payload or b"",
            mode=snapshot.mode,
            secret=path.name == "auth.json",
        )
        return
    try:
        path.unlink(missing_ok=True)
        if path.parent.exists():
            _note_directory(path.parent)
    except OSError as exc:
        raise SwitchError(f"unable to remove {path} during rollback: {exc}") from exc


_defer_directory_sync_depth = 0
_deferred_dirs: set[Path] = set()


def _note_directory(path: Path) -> None:
    if _defer_directory_sync_depth == 0:
        fsync_directory(path)
    else:
        _deferred_dirs.add(path)


def mark_directory_dirty(path: Path) -> None:
    """fsync a directory now, or once when the active batch exits."""
    _note_directory(path)


@contextmanager
def defer_directory_sync() -> Iterator[None]:
    """Batch many atomic writes with a single directory fsync per parent dir.

    While this context is active, :func:`default_atomic_write_bytes` records
    each affected directory instead of fsyncing it immediately. When the
    outermost context exits, every affected directory is fsynced exactly once.
    Nested contexts share the same collected directories.
    """
    global _defer_directory_sync_depth, _deferred_dirs
    _defer_directory_sync_depth += 1
    try:
        yield
    finally:
        _defer_directory_sync_depth -= 1
        if _defer_directory_sync_depth == 0:
            dirs = _deferred_dirs
            _deferred_dirs = set()
            for directory in dirs:
                fsync_directory(directory)


def apply_changes(changes: Sequence[FileChange]) -> None:
    snapshots = [(change, snapshot_file(change.path)) for change in changes]
    committed: list[tuple[Any, FileSnapshot]] = []

    try:
        with defer_directory_sync():
            for change, before in snapshots:
                committed.append((change.path, before))
                try:
                    if change.payload is None:
                        change.path.unlink(missing_ok=True)
                        _note_directory(change.path.parent)
                    else:
                        atomic_write_bytes(
                            change.path,
                            change.payload,
                            secret=change.secret,
                            mode=SECRET_FILE_MODE if change.secret else None,
                        )
                except Exception as exc:
                    raise SwitchError(f"unable to commit state changes: {exc}") from exc
    except Exception:
        # Roll back fully inside a fresh batch so a single directory fsync is
        # still enough to persist every restored entry.
        with defer_directory_sync():
            for path, before in reversed(committed):
                restore_file_snapshot(path, before)
        raise


def default_atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    secret: bool = False,
    mode: int | None = None,
) -> None:
    ensure_private_dir(path.parent)
    target_mode = mode or (SECRET_FILE_MODE if secret else DEFAULT_FILE_MODE)

    pid = os.getpid()
    tmp_path = None
    try:
        tmp_path = path.with_name(f".tmp.{path.name}.{pid}")

        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY

        fd = os.open(tmp_path, flags, target_mode)
        try:
            chmod_if_supported(tmp_path, target_mode)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)

        chmod_if_supported(tmp_path, target_mode)
        os.replace(tmp_path, path)
        tmp_path = None
        if secret:
            chmod_if_supported(path, SECRET_FILE_MODE)
        if _defer_directory_sync_depth == 0:
            fsync_directory(path.parent)
        else:
            _deferred_dirs.add(path.parent)
    except OSError as exc:
        raise SwitchError(f"unable to write {path}: {exc}") from exc
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    secret: bool = False,
    mode: int | None = None,
) -> None:
    mod = (
        sys.modules.get("cli.codex_provider")
        or sys.modules.get("codex_provider")
        or sys.modules.get("cli.opencode_provider")
        or sys.modules.get("opencode_provider")
    )
    if (
        mod
        and hasattr(mod, "atomic_write_bytes")
        and mod.atomic_write_bytes is not None
    ):
        func = mod.atomic_write_bytes
        if func is not atomic_write_bytes and not getattr(func, "_in_call", False):
            try:
                func._in_call = True
                return func(path, data, secret=secret, mode=mode)
            finally:
                func._in_call = False
    default_atomic_write_bytes(path, data, secret=secret, mode=mode)


class FileLockManager:
    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._lock_depth = 0
        self._lock_file: Any = None

    def acquire(self) -> None:
        if self._lock_depth > 0:
            self._lock_depth += 1
            return

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = self.lock_path.open("a+b")
        try:
            if os.name == "nt" and msvcrt:
                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            elif fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            else:
                raise SwitchError("file locking is not supported on this platform")
            self._write_owner(lock_file)
            self._lock_file = lock_file
            self._lock_depth = 1
        except OSError as exc:
            lock_file.close()
            raise SwitchError(f"unable to lock state: {exc}") from exc

    def _write_owner(self, lock_file: Any) -> None:
        payload = json.dumps(
            {"pid": os.getpid(), "started_at_ms": int(time.time() * 1000)}
        ).encode("utf-8")
        lock_file.seek(0)
        lock_file.truncate()
        if os.name == "nt":
            # msvcrt locks the first byte of the file; keep that byte as a
            # placeholder so the owner payload stays readable while held.
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.write(payload)
        lock_file.flush()

    def release(self) -> None:
        if self._lock_depth > 1:
            self._lock_depth -= 1
            return

        if self._lock_depth == 1:
            self._lock_depth = 0
            if self._lock_file:
                try:
                    self._lock_file.seek(0)
                    self._lock_file.truncate()
                    if os.name == "nt" and msvcrt:
                        self._lock_file.seek(0)
                        msvcrt.locking(self._lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    elif fcntl is not None:
                        fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                self._lock_file.close()
                self._lock_file = None

    def __enter__(self) -> FileLockManager:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.release()


@dataclass(frozen=True)
class LockInspection:
    state: str
    pid: int | None = None
    started_at_ms: int | None = None


def _read_lock_owner(lock_file: Any) -> tuple[int | None, int | None]:
    try:
        lock_file.seek(1 if os.name == "nt" else 0)
        raw = lock_file.read()
        if not raw:
            return None, None
        payload = json.loads(raw.decode("utf-8"))
        pid = payload.get("pid") if isinstance(payload, dict) else None
        started = payload.get("started_at_ms") if isinstance(payload, dict) else None
        return (
            pid if isinstance(pid, int) else None,
            started if isinstance(started, int) else None,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, None


def inspect_file_lock(path: Path) -> LockInspection:
    if not path.exists():
        return LockInspection("free")
    if fcntl is None and msvcrt is None:
        return LockInspection("unknown")
    try:
        lock_file = path.open("a+b")
    except OSError:
        return LockInspection("unknown")
    try:
        if os.name == "nt":
            lock_file.seek(0, os.SEEK_END)
            if lock_file.tell() == 0:
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                pid, started = _read_lock_owner(lock_file)
                return LockInspection("held", pid, started)
            with suppress(OSError):
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            pid, started = _read_lock_owner(lock_file)
            if pid is None:
                return LockInspection("free")
            return LockInspection("stale", pid, started)
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                return LockInspection("unknown")
            pid, started = _read_lock_owner(lock_file)
            return LockInspection("held", pid, started)
        with suppress(OSError):
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        pid, started = _read_lock_owner(lock_file)
        if pid is None:
            return LockInspection("free")
        return LockInspection("stale", pid, started)
    finally:
        lock_file.close()
