from __future__ import annotations

import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from demon_lucy.modules.git import operations
from demon_lucy.modules.git.ops import command_ops


@pytest.fixture
def index_lock(tmp_path):
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    return git / "index.lock"


def _age(lock: Path):
    timestamp = time.time() - 3600
    os.utime(lock, (timestamp, timestamp))


def _cleanup(lock: Path):
    return operations.clear_stale_index_lock(str(lock.parent.parent))


def test_recent_and_missing_locks_do_not_scan_processes(index_lock, monkeypatch):
    def unexpected_scan(_):
        pytest.fail("should only inspect descriptors for stale index locks")

    monkeypatch.setattr(command_ops, "_has_open_descriptor", unexpected_scan)
    assert not _cleanup(index_lock)
    index_lock.touch()
    assert not _cleanup(index_lock)
    assert index_lock.exists()


@pytest.mark.skipif(
    not sys.platform.startswith(("linux", "android")),
    reason="requires procfs on Linux or Android",
)
def test_old_lock_with_open_descriptor_is_quiet_until_released(index_lock, caplog):
    with index_lock.open("wb"):
        _age(index_lock)
        assert not _cleanup(index_lock)
        assert index_lock.exists()
        assert not caplog.records
    assert _cleanup(index_lock)
    assert not index_lock.exists()


@pytest.mark.skipif(
    not sys.platform.startswith(("linux", "android")),
    reason="requires procfs on Linux or Android",
)
def test_process_holding_stale_lock_can_finish_during_retry(
    index_lock, monkeypatch, caplog
):
    repo = index_lock.parent.parent
    env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
    (repo / "note").write_text("saved")
    command = (
        "import sys\n"
        "with open(sys.argv[1], 'xb'):\n"
        "    print('owned', flush=True)\n"
        "    sys.stdin.read(1)\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", command, str(index_lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            assert child.stdout.readline().strip() == "owned"
            _age(index_lock)

            def finish(seconds):
                assert index_lock.exists()
                child.stdin.write("x")
                child.stdin.flush()
                assert child.wait(timeout=5) == 0

            monkeypatch.setattr(
                command_ops, "time", SimpleNamespace(time=time.time, sleep=finish)
            )
            with caplog.at_level(logging.INFO):
                result = operations.run_git(None, str(repo), ["add", "note"], env, 5)
            assert result.returncode == 0
            assert (repo / ".git" / "index").is_file()
            assert "reason=index_lock_active" in caplog.text
            assert caplog.text.count("git.index_lock_removed") == 1
            assert all(record.levelno < logging.ERROR for record in caplog.records)
        finally:
            if child.poll() is None:
                child.kill()


@pytest.mark.parametrize("replace", [True, False])
def test_refresh_or_replacement_during_inspection_is_preserved(
    index_lock, monkeypatch, replace
):
    index_lock.touch()
    _age(index_lock)

    def concurrent_operation(_):
        if replace:
            index_lock.rename(index_lock.with_name("old"))
        index_lock.write_text("new")
        return False

    monkeypatch.setattr(command_ops, "_has_open_descriptor", concurrent_operation)
    assert not _cleanup(index_lock)
    assert index_lock.read_text() == "new"


@pytest.mark.skipif(os.name != "posix", reason="requires symlinks")
def test_never_remove_symlink(index_lock):
    target = index_lock.with_name("other")
    target.write_text("keep")
    _age(target)
    index_lock.symlink_to(target)
    assert not _cleanup(index_lock)
    assert index_lock.is_symlink()
    assert target.read_text() == "keep"
