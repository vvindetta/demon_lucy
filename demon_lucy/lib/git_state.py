from __future__ import annotations

import errno
import logging
import os
import secrets
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import BinaryIO

from demon_lucy.lib.logfmt import log_record
from demon_lucy.lib.operating_system import OperatingSystem
from demon_lucy.lib.path import git_common_dir_for_repo_root, git_dir_for_repo_root

SYNC_SUCCESS_MARKER_FILE_NAME = "demon_lucy-last-sync-success.timestamp"
REPO_PROCESS_LOCK_FILE_NAME = "demon_lucy-sync.lock"


class GitRepoBusyError(Exception):
    """A repository operation can be retried after its current owner finishes."""


@contextmanager
def locked_git_repo(
    repo_root: str,
    *,
    wait_timeout_seconds: float,
    retry_sleep_seconds: float,
    stale_seconds: float,
    operating_system: OperatingSystem,
    event_id: str = "",
) -> Iterator[None]:
    """Acquire Lucy's shared process lock; never run unlocked on an IO error."""
    lock_path = repo_process_lock_path(repo_root)
    if lock_path is None:
        raise ValueError(f"not a Git repository: {repo_root}")
    deadline = time.monotonic() + max(0, wait_timeout_seconds)
    while not try_create_repo_process_lock(lock_path):
        if remove_stale_repo_process_lock(
            lock_path,
            wait_timeout_seconds=wait_timeout_seconds,
            stale_seconds=stale_seconds,
            operating_system=operating_system,
        ):
            logging.getLogger(__name__).warning(
                log_record(
                    "git.repo_lock_removed",
                    id=event_id,
                    reason="stale",
                    repo=repo_root,
                    lock=lock_path,
                )
            )
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GitRepoBusyError(f"repository is busy: {repo_root}")
        time.sleep(min(remaining, max(0.01, retry_sleep_seconds)))
    try:
        yield
    finally:
        if not release_repo_process_lock(lock_path):
            raise OSError(f"failed to release repository lock: {lock_path}")


def sync_success_marker_path(repo_root: str) -> str:
    git_dir = git_dir_for_repo_root(repo_root)
    if not git_dir:
        return ""
    return os.path.join(git_dir, SYNC_SUCCESS_MARKER_FILE_NAME)


def write_sync_success_timestamp(
    repo_root: str, timestamp_seconds: float | None = None
) -> bool:
    marker_path = sync_success_marker_path(repo_root)
    if not marker_path:
        return False
    marker_dir = os.path.dirname(marker_path)
    ts_value = float(time.time() if timestamp_seconds is None else timestamp_seconds)
    text_value = f"{int(ts_value)}\n"
    temp_path = f"{marker_path}.tmp"

    try:
        os.makedirs(marker_dir, exist_ok=True)
        with open(temp_path, "w", encoding="utf-8") as handle:
            handle.write(text_value)
        os.replace(temp_path, marker_path)
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False
    return True


def read_sync_success_timestamp(repo_root: str) -> float | None:
    marker_path = sync_success_marker_path(repo_root)
    if not marker_path:
        return None
    try:
        with open(marker_path, "r", encoding="utf-8") as handle:
            raw_value = handle.read().strip()
    except OSError:
        return None

    if not raw_value:
        return None

    try:
        return float(raw_value)
    except ValueError:
        return None


def repo_process_lock_path(repo_root: str) -> str | None:
    # Linked worktrees share refs and info/exclude, so they must share this lock.
    git_dir = git_common_dir_for_repo_root(repo_root)
    if not git_dir:
        return None
    return os.path.join(git_dir, REPO_PROCESS_LOCK_FILE_NAME)


def _read_owner(lock: BinaryIO) -> tuple[int | None, bytes, bool]:
    fields = dict(
        line.split(b"=", 1) for line in lock.read(1024).splitlines() if b"=" in line
    )
    try:
        pid = int(fields.get(b"pid", b""))
    except ValueError:
        pid = None
    if pid is not None and not 0 < pid <= 0xFFFFFFFF:
        pid = None
    return pid, fields.get(b"token", b""), fields.get(b"flock") == b"1"


def lock_owner_pid(lock_path: str) -> int | None:
    try:
        with open(lock_path, "rb") as lock:
            return _read_owner(lock)[0]
    except OSError:
        return None


def _posix_pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OverflowError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _windows_pid_is_alive(pid: int) -> bool:
    try:
        import ctypes
        from ctypes import wintypes
    except (ImportError, AttributeError):
        return True

    error_invalid_parameter = 87
    process_query_limited_information = 0x1000
    still_active = 259

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
    except (AttributeError, OSError):
        return True

    handle = kernel32.OpenProcess(
        process_query_limited_information,
        False,
        pid,
    )
    if not handle:
        return ctypes.get_last_error() != error_invalid_parameter

    exit_code = wintypes.DWORD()
    try:
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def pid_is_alive(pid: int, *, operating_system: OperatingSystem) -> bool:
    if pid <= 0:
        return False
    if operating_system == "windows":
        return _windows_pid_is_alive(pid)
    return _posix_pid_is_alive(pid)


def _take_advisory_lock(lock: BinaryIO) -> bool:
    """Keep the descriptor locked for the owner's lifetime when supported.

    An occupied lock raises BlockingIOError. Platforms or filesystems without
    flock retain the existing exclusive-create and PID protocol.
    """
    if os.name != "posix":
        return False
    import fcntl

    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            return False
        raise
    return True


def _same_lock(lock_path: str, lock: BinaryIO) -> bool:
    try:
        return os.path.samestat(os.fstat(lock.fileno()), os.lstat(lock_path))
    except FileNotFoundError:
        return False


def _unlink_lock(lock_path: str, lock: BinaryIO) -> bool:
    # Another cleaner may already have replaced this directory entry.
    if not _same_lock(lock_path, lock):
        return False
    if os.name == "nt":
        lock.close()
    os.unlink(lock_path)
    return True


def remove_stale_repo_process_lock(
    lock_path: str,
    *,
    wait_timeout_seconds: float,
    stale_seconds: float,
    operating_system: OperatingSystem,
    on_removed: Callable[[str, float, int | None], None] | None = None,
) -> bool:
    try:
        info = os.lstat(lock_path)
        if not stat.S_ISREG(info.st_mode):
            return False
        # A creator needs time to acquire its descriptor lock and publish its
        # identity. In particular, zero-wait readers must not race an empty file.
        if not info.st_size and time.time() - info.st_mtime < 0.1:
            return False
        with open(lock_path, "rb") as lock:
            acquired = _take_advisory_lock(lock)
            owner_pid, _, used_flock = _read_owner(lock)
            age = max(0.0, time.time() - os.fstat(lock.fileno()).st_mtime)
            # A successful flock on a file published by a flock owner proves
            # that the old descriptor closed, even if its PID was recycled.
            if not (acquired and used_flock):
                if owner_pid is not None:
                    if pid_is_alive(owner_pid, operating_system=operating_system):
                        return False
                elif age < min(stale_seconds, wait_timeout_seconds):
                    return False
            if not _unlink_lock(lock_path, lock):
                return False
    except OSError:
        # Busy owners, concurrent cleanup and inaccessible metadata are quiet.
        return False
    if on_removed is not None:
        on_removed(lock_path, age, owner_pid)
    return True


def repo_process_lock_is_active(
    repo_root: str,
    *,
    wait_timeout_seconds: float,
    stale_seconds: float,
    operating_system: OperatingSystem,
    on_stale_removed: Callable[[str, float, int | None], None] | None = None,
) -> bool:
    lock_path = repo_process_lock_path(repo_root)
    if not lock_path:
        return False
    if not os.path.exists(lock_path):
        return False
    remove_stale_repo_process_lock(
        lock_path,
        wait_timeout_seconds=wait_timeout_seconds,
        stale_seconds=stale_seconds,
        operating_system=operating_system,
        on_removed=on_stale_removed,
    )
    return os.path.exists(lock_path)


@dataclass
class _OwnedLock:
    file: BinaryIO
    token: bytes
    pid: int

    def __del__(self) -> None:
        # A thread exiting without the normal finally block must not leave a
        # live advisory lock on behalf of the whole long-running daemon.
        self.file.close()


class _ThreadLocks(threading.local):
    def __init__(self) -> None:
        self.owned: dict[str, _OwnedLock] = {}


_locks = _ThreadLocks()


def try_create_repo_process_lock(lock_path: str) -> bool:
    """Acquire on this thread. The descriptor closes on release or thread exit."""
    try:
        lock = open(lock_path, "x+b")
    except FileExistsError:
        return False

    try:
        try:
            advisory = _take_advisory_lock(lock)
        except BlockingIOError:
            # A cleaner won the short race between creation and publication.
            lock.close()
            return False
        if not _same_lock(lock_path, lock):
            lock.close()
            return False
        token = secrets.token_hex(16).encode("ascii")
        pid = os.getpid()
        header = f"pid={pid}\ncreated_ts={int(time.time())}\nflock={int(advisory)}\n"
        lock.write(header.encode("ascii") + b"token=" + token + b"\n")
        lock.flush()
        _locks.owned[lock_path] = _OwnedLock(lock, token, pid)
    except BaseException:
        with lock:
            _unlink_lock(lock_path, lock)
        raise
    return True


def release_repo_process_lock(lock_path: str) -> bool:
    owner = _locks.owned.pop(lock_path, None)
    if owner is None:
        return not os.path.lexists(lock_path)
    try:
        with owner.file as lock:
            lock.seek(0)
            pid, token, _ = _read_owner(lock)
            if owner.pid != os.getpid() or pid != owner.pid or token != owner.token:
                return False
            return _unlink_lock(lock_path, lock) or not os.path.lexists(lock_path)
    except OSError:
        return False
