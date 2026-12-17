from __future__ import annotations

import multiprocessing
import os
import threading
import time
from pathlib import Path

import pytest

from demon_lucy.lib import git_state
from demon_lucy.lib.operating_system import OperatingSystem


def test_pid_is_alive_rejects_non_positive_pids() -> None:
    assert (
        git_state.pid_is_alive(
            0,
            operating_system=OperatingSystem.LINUX,
        )
        is False
    )
    assert (
        git_state.pid_is_alive(
            -1,
            operating_system=OperatingSystem.WINDOWS,
        )
        is False
    )


def test_pid_is_alive_detects_current_process() -> None:
    assert (
        git_state.pid_is_alive(
            os.getpid(),
            operating_system=OperatingSystem.LINUX,
        )
        is True
    )


def test_pid_is_alive_uses_windows_api_branch_without_os_kill(monkeypatch) -> None:
    monkeypatch.setattr(
        git_state.os,
        "kill",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("Windows pid checks must not use os.kill")
        ),
    )
    monkeypatch.setattr(git_state, "_windows_pid_is_alive", lambda pid: pid == 123)

    assert (
        git_state.pid_is_alive(
            123,
            operating_system=OperatingSystem.WINDOWS,
        )
        is True
    )
    assert (
        git_state.pid_is_alive(
            124,
            operating_system=OperatingSystem.WINDOWS,
        )
        is False
    )


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    return str(tmp_path)


def _lock(repo: str, wait: float = 0):
    return git_state.locked_git_repo(
        repo,
        wait_timeout_seconds=wait,
        retry_sleep_seconds=0.01,
        stale_seconds=0,
        operating_system=OperatingSystem.LINUX,
    )


def _active(repo: str, *, wait: float = 30.0, stale: float = 1800.0) -> bool:
    return git_state.repo_process_lock_is_active(
        repo,
        wait_timeout_seconds=wait,
        stale_seconds=stale,
        operating_system=OperatingSystem.LINUX,
    )


def _age(path: str, seconds: int = 7200) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def test_busy_even_past_expiry_and_cannot_release_another_thread_lock(repo, caplog):
    path = git_state.repo_process_lock_path(repo)
    attempts = []
    with _lock(repo):
        _age(path)
        assert git_state.lock_owner_pid(path) == os.getpid()
        assert _active(repo, wait=0, stale=0)
        with pytest.raises(git_state.GitRepoBusyError):
            with _lock(repo):
                pytest.fail("overlapping owners")
        thread = threading.Thread(
            target=lambda: attempts.append(git_state.release_repo_process_lock(path))
        )
        thread.start()
        thread.join()
        assert attempts == [False]
        assert _active(repo)
    assert not _active(repo)
    assert not caplog.records


@pytest.mark.parametrize("use_fallback", [False, True])
def test_legacy_and_fallback_live_pid_survive_age(repo, monkeypatch, use_fallback):
    path = git_state.repo_process_lock_path(repo)
    if use_fallback:
        monkeypatch.setattr(git_state, "_take_advisory_lock", lambda *_: False)
        assert git_state.try_create_repo_process_lock(path)
    else:
        Path(path).write_text(f"pid={os.getpid()}\n")
    try:
        _age(path)
        assert _active(repo, wait=0, stale=0)
        assert os.path.exists(path)
    finally:
        if use_fallback:
            assert git_state.release_repo_process_lock(path)


@pytest.mark.parametrize(
    "data", [b"", b"pid=invalid\n", b"pid=\xff", b"pid=" + b"9" * 99]
)
def test_malformed_lock_has_grace_period_then_recovers(repo, data):
    path = git_state.repo_process_lock_path(repo)
    Path(path).write_bytes(data)
    assert _active(repo)
    _age(path, seconds=90)
    assert not _active(repo)
    assert not os.path.exists(path)
    with _lock(repo):
        assert _active(repo)


def test_acquisition_error_cleans_own_partial_file(repo, monkeypatch):
    def fail(*args):
        raise OSError("cannot initialize lock")

    monkeypatch.setattr(git_state.secrets, "token_hex", fail)
    with pytest.raises(OSError, match="cannot initialize"):
        with _lock(repo):
            pytest.fail("acquired without a lock")
    assert not os.path.exists(git_state.repo_process_lock_path(repo))


def test_exception_in_owner_releases_lock(repo):
    with pytest.raises(ValueError, match="test failure"):
        with _lock(repo):
            raise ValueError("test failure")
    assert not _active(repo)
    with _lock(repo):
        assert _active(repo)


@pytest.mark.skipif(os.name != "posix", reason="requires replacing an open file")
@pytest.mark.parametrize("replace_inode", [True, False])
def test_release_does_not_delete_replacement(repo, replace_inode):
    path = Path(git_state.repo_process_lock_path(repo))
    assert git_state.try_create_repo_process_lock(str(path))
    if replace_inode:
        path.unlink()
    replacement = f"pid={os.getpid()}\ntoken=another\n"
    path.write_text(replacement)
    assert not git_state.release_repo_process_lock(str(path))
    assert path.read_text() == replacement


@pytest.mark.skipif(os.name != "posix", reason="requires replacing an open file")
def test_concurrent_reclamation_preserves_new_owner(repo, monkeypatch):
    path = Path(git_state.repo_process_lock_path(repo))
    path.write_text("pid=999999\n")

    def swap(pid, *, operating_system):
        path.unlink()
        path.write_text(f"pid={os.getpid()}\n")
        return False

    monkeypatch.setattr(git_state, "pid_is_alive", swap)
    assert _active(repo)
    assert git_state.lock_owner_pid(str(path)) == os.getpid()


@pytest.mark.skipif(os.name != "posix", reason="requires flock")
def test_owner_thread_exited_without_release(repo):
    path = git_state.repo_process_lock_path(repo)
    acquired = []
    thread = threading.Thread(
        target=lambda: acquired.append(git_state.try_create_repo_process_lock(path))
    )
    thread.start()
    thread.join()
    assert acquired == [True]
    assert git_state.lock_owner_pid(path) == os.getpid()
    if b"flock=1" not in Path(path).read_bytes():
        pytest.skip("filesystem has no advisory locking")
    assert not _active(repo)
    with _lock(repo):
        assert _active(repo)


def _hold_lock(repo, ready):
    with _lock(repo):
        ready.set()
        time.sleep(60)


def test_live_process_then_abrupt_exit_recovers_immediately(repo, caplog):
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    child = context.Process(target=_hold_lock, args=(repo, ready))
    child.start()
    path = git_state.repo_process_lock_path(repo)
    try:
        assert ready.wait(10)
        _age(path)
        assert git_state.lock_owner_pid(path) == child.pid
        assert _active(repo, wait=0, stale=0)
        with pytest.raises(git_state.GitRepoBusyError):
            with _lock(repo):
                pytest.fail("live owner was displaced")
        assert not caplog.records
        os.utime(path)
    finally:
        child.kill()
        child.join(10)
    assert child.exitcode
    with _lock(repo):
        assert git_state.lock_owner_pid(path) == os.getpid()
    assert sum("git.repo_lock_removed" in r.message for r in caplog.records) == 1
    assert not _active(repo)


def _exercise_lock(repo, start):
    assert start.wait(10)
    sentinel = Path(repo) / "critical-section"
    for _ in range(10):
        with _lock(repo, wait=5):
            sentinel.touch(exist_ok=False)
            time.sleep(0.001)
            sentinel.unlink()


def test_competing_cleaners_and_writers_never_overlap(repo):
    Path(git_state.repo_process_lock_path(repo)).write_text("pid=999999\n")
    context = multiprocessing.get_context("spawn")
    start = context.Event()
    children = [
        context.Process(target=_exercise_lock, args=(repo, start)) for _ in range(4)
    ]
    for child in children:
        child.start()
    start.set()
    try:
        for child in children:
            child.join(15)
            assert child.exitcode == 0
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                child.join(5)
    assert not _active(repo)
