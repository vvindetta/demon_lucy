"""Git event handling with local-only repositories and controlled failures."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from dataclasses import replace

import pytest

from demon_lucy.lib.args.models import ArgSource
from demon_lucy.lib.args.parser import parse_args
from demon_lucy.lib.git_state import read_sync_success_timestamp
from demon_lucy.lib.operating_system import OperatingSystem
from demon_lucy.modules.git import Git, retry as retry_module, worker
from demon_lucy.modules.git.config import GIT_TEMPLATE
from demon_lucy.modules.git.retry import Failure, Retry
from demon_lucy.modules.git.scheduler import Request
from demon_lucy.runtime import DEMON_LUCY_STARTUP_TEMPLATE


def args(*flags):
    return parse_args(
        args=list(flags),
        template=[*DEMON_LUCY_STARTUP_TEMPLATE, *GIT_TEMPLATE],
        source=ArgSource.CONFIG,
    )


def request(root, settings=None, *, event_id="evt-save", path="note"):
    return Request(
        str(root),
        "modified",
        [str(root / path)],
        settings or args(),
        OperatingSystem.LINUX,
        event_id,
    )


def submit(module, event):
    return worker.process_event(
        module,
        event.repo_root,
        event.event_type,
        event.paths,
        event.args,
        event.operating_system,
        True,
        event.event_id,
    )


def wait_for(ready, *, seconds=5):
    deadline = time.monotonic() + seconds
    while not ready():
        if time.monotonic() >= deadline:
            pytest.fail(f"Condition still false after {seconds}s")
        time.sleep(0.01)


def git(root, *argv):
    return subprocess.check_output(
        ["git", *argv], cwd=root, text=True, timeout=10, stderr=subprocess.PIPE
    ).strip()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")
    notifications = []
    monkeypatch.setattr(
        worker, "safe_notify", lambda **fields: notifications.append(fields)
    )
    return notifications


@pytest.fixture
def checkout(tmp_path):
    repo, remote = tmp_path / "work", tmp_path / "local.git"
    git(tmp_path, "init", "-b", "main", str(repo))
    git(tmp_path, "init", "-b", "main", "--bare", str(remote))
    (repo / "note").write_text("first\n")
    git(repo, "add", "note")
    git(repo, "commit", "-qm", "init")
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-u", "origin", "main")
    return repo, remote


def test_default_and_explicit_push_settings(tmp_path):
    default = worker._batch(request(tmp_path))
    assert (default.pack_threads, default.push_nice) == (2, 10)
    assert default.adaptive_push_timeout and default.push_timeout_seconds == 3600
    custom = worker._batch(
        request(
            tmp_path,
            args(
                "--git-push-timeout-seconds",
                "20",
                "--git-pack-threads",
                "0",
                "--git-push-nice",
                "0",
            ),
        )
    )
    assert not custom.adaptive_push_timeout and custom.push_timeout_seconds == 20
    assert (custom.pack_threads, custom.push_nice) == (0, 0)


def test_1000_saves_coalesce_without_a_timer(tmp_path):
    module = Git()
    running, release = threading.Event(), threading.Event()
    batches, threads = [], set()
    settings = args()

    def consume(queue):
        threads.add(threading.get_ident())
        batches.append(queue.take())
        running.set()
        assert release.wait(timeout=5)

    try:
        module.scheduler.submit(request(tmp_path, settings), consume)
        assert running.wait(timeout=1)
        for i in range(1000):
            module.scheduler.submit(request(tmp_path, settings, path=str(i)), consume)
        assert len(module.scheduler._active) == 1
    finally:
        release.set()
    wait_for(lambda: not module.scheduler._active)
    assert len(threads) == 1
    assert [b.changed_events for b in batches] == [1, 1000]
    assert len(batches[1].paths) <= 30


def test_independent_repositories_run_concurrently(tmp_path):
    module = Git()
    active = threading.Barrier(3, timeout=3)

    def wait_together(queue):
        queue.take()
        active.wait()

    for repo in ("a", "b"):
        module.scheduler.submit(request(tmp_path / repo), wait_together)
    active.wait()
    wait_for(lambda: not module.scheduler._active)


@pytest.mark.skipif(os.name != "posix", reason="shell hook")
def test_local_commits_while_real_push_is_blocked(checkout, tmp_path, isolated):
    repo, remote = checkout
    module = Git()
    # The hook runs after Git selects the commit being pushed.
    start, release = tmp_path / "started", tmp_path / "release"
    hook = repo / ".git/hooks/pre-push"
    hook.write_text(
        "#!/bin/sh\n"
        "echo push >> ../started\n"
        "i=0\nwhile [ ! -f ../release ]; do\n"
        '  sleep 0.02; i=$((i+1)); [ "$i" -lt 500 ] || exit 1\n'
        "done\n"
    )
    hook.chmod(0o755)
    event = request(repo)
    try:
        (repo / "note").write_text("sent first\n")
        submit(module, event)
        wait_for(start.is_file, seconds=2)
        assert git(repo, "show", "HEAD:note") == "sent first"
        for number in range(4):
            value = f"saved during push {number}"
            (repo / "note").write_text(value + "\n")
            submit(module, request(repo, event.args, event_id=f"save-{number}"))
            wait_for(lambda: git(repo, "show", "HEAD:note") == value, seconds=1)
            assert not git(repo, "status", "--porcelain")
        assert git(remote, "show", "HEAD:note") == "first"
        assert read_sync_success_timestamp(str(repo)) is None
        assert (repo / ".git/demon_lucy-sync.lock").is_file()
        assert start.read_text().splitlines() == ["push"]
    finally:
        release.touch()
        wait_for(lambda: not module.scheduler._active)
    assert start.read_text().splitlines() == ["push", "push"]
    assert git(repo, "rev-parse", "HEAD") == git(remote, "rev-parse", "HEAD")
    assert read_sync_success_timestamp(str(repo))
    assert not (repo / ".git/demon_lucy-sync.lock").exists()
    assert isolated == []


def test_backoff_obeys_budget_and_caps_delay(tmp_path):
    retry = Retry()
    batch = worker._batch(
        request(
            tmp_path,
            args(
                "--git-sync-retry-backoff-start-seconds",
                "1",
                "--git-sync-retry-backoff-max-seconds",
                "4",
                "--git-sync-retry-window-seconds",
                "11",
            ),
        )
    )
    for now, expected in ((0, 1), (1, 3), (3, 7), (7, 11)):
        assert retry.schedule(batch, Failure("offline"), now, started=now)
        assert retry.retry_at == expected
    assert not retry.schedule(batch, Failure("offline"), 11, started=11)
    assert retry.retry_at == 311


def result(code=0, text=""):
    return subprocess.CompletedProcess(["git", "push"], code, "", text)


def test_network_backoff_allows_commits_without_restarting_push(
    checkout, monkeypatch, isolated
):
    repo, remote = checkout
    module = Git()
    times = []
    save_count = []
    real_save = worker.save_changes
    real_push = worker.run_push

    def save(*a):
        save_count.append(1)
        return real_save(*a)

    def push(batch, *, negotiate):
        times.append(time.monotonic())
        if len(times) == 1:
            return result(1, "network is unreachable")
        assert negotiate
        return real_push(batch, negotiate=negotiate)

    monkeypatch.setattr(worker, "save_changes", save)
    monkeypatch.setattr(worker, "run_push", push)
    settings = args("--git-sync-retry-backoff-start-seconds", "1")
    (repo / "note").write_text("offline\n")
    submit(module, request(repo, settings))
    lock = repo / ".git/demon_lucy-sync.lock"
    wait_for(lambda: times and not lock.exists())
    (repo / "note").write_text("second\n")
    submit(module, request(repo, settings))
    wait_for(lambda: git(repo, "show", "HEAD:note") == "second", seconds=0.8)
    assert len(times) == 1
    wait_for(lambda: not module.scheduler._active)
    assert git(remote, "show", "HEAD:note") == "second"
    assert len(save_count) == len(times) == 2
    assert times[1] - times[0] >= 0.98
    assert not isolated


@pytest.mark.parametrize("failure", ["timeout", "auth", "busy", "offline"])
def test_failures_share_budget_and_never_spam(checkout, monkeypatch, failure, isolated):
    repo, _ = checkout
    module = Git()
    attempts = []
    monkeypatch.setattr(retry_module, "_FAILURE_COOLDOWN_SECONDS", 0.5)
    expected = 1 if failure == "auth" else 2
    recovered = threading.Event()

    def send(batch, *, negotiate):
        attempts.append(negotiate)
        if recovered.is_set():
            return result()
        if failure == "timeout":
            raise subprocess.TimeoutExpired(["git", "push"], 1)
        return result(
            1,
            {
                "auth": "Permission denied (publickey).",
                "busy": "cannot lock ref: busy",
                "offline": "connection refused",
            }[failure],
        )

    monkeypatch.setattr(worker, "run_push", send)
    monkeypatch.setattr(
        worker, "safe_pull_merge", lambda *a, **kw: pytest.fail("unexpected merge")
    )
    settings = args(
        "--git-sync-retry-window-seconds",
        "0.35",
        "--git-sync-retry-backoff-start-seconds",
        "0.2",
    )
    submit(module, request(repo, settings))
    wait_for(lambda: not module.scheduler._active)
    assert len(attempts) == expected
    assert read_sync_success_timestamp(str(repo)) is None
    for i in range(10):
        (repo / "note").write_text(f"offline {i}\n")
        submit(module, request(repo, settings))
    wait_for(lambda: git(repo, "show", "HEAD:note") == "offline 9")
    assert len(attempts) == expected
    recovered.set()
    wait_for(lambda: not module.scheduler._active)
    assert len(attempts) == expected + 1
    assert read_sync_success_timestamp(str(repo))
    assert len(isolated) == int(failure in {"auth", "timeout"})
    if isolated:
        assert isolated[0]["name"] == f"git-sync:{repo}"


def test_remote_changes_are_merged_and_retried_once(checkout, tmp_path, isolated):
    repo, remote = checkout
    peer = tmp_path / "peer"
    git(tmp_path, "clone", str(remote), str(peer))
    (peer / "peer").write_text("peer\n")
    git(peer, "add", "peer")
    git(peer, "commit", "-qm", "peer")
    git(peer, "push")
    (repo / "note").write_text("ours\n")
    batch = worker._batch(request(repo))
    assert worker.process_batch(
        Git(), batch, args(), operating_system=OperatingSystem.LINUX
    )
    assert git(remote, "show", "HEAD:note") == "ours"
    assert git(remote, "show", "HEAD:peer") == "peer"
    assert git(remote, "rev-parse", "HEAD") == git(repo, "rev-parse", "HEAD")
    assert not isolated


def test_remote_rejection_without_auto_merge_does_not_pull(
    checkout, monkeypatch, isolated
):
    repo, _ = checkout
    batch = worker._batch(request(repo))
    batch.policy = replace(batch.policy, auto_merge_on_push=False)
    monkeypatch.setattr(
        worker, "run_push", lambda *a, **kw: result(1, "[rejected] (fetch first)")
    )
    monkeypatch.setattr(
        worker, "safe_pull_merge", lambda *a, **kw: pytest.fail("unexpected merge")
    )
    assert not worker.process_batch(
        Git(), batch, args(), operating_system=OperatingSystem.LINUX
    )
    assert len(isolated) == 1


@pytest.mark.parametrize("owner", ["live", "dead", "legacy"])
def test_lock_recovery_is_quiet(checkout, isolated, owner):
    repo, _ = checkout
    lock = repo / ".git/demon_lucy-sync.lock"
    lock.write_text(
        {"live": f"pid={os.getpid()}\n", "dead": "pid=999999999\n", "legacy": ""}[owner]
    )
    os.utime(lock, (1, 1))
    settings = args("--sys-git-repo-lock-wait-timeout-seconds", "0.03")
    success = worker.process_batch(
        Git(),
        worker._batch(request(repo, settings)),
        settings,
        operating_system=OperatingSystem.LINUX,
    )
    assert success == (owner != "live")
    assert lock.exists() == (owner == "live")
    assert not isolated


def test_restart_oneshot_flushes_committed_work(checkout, isolated):
    repo, remote = checkout
    (repo / "note").write_text("saved\n")
    git(repo, "commit", "-am", "local")
    assert not git(repo, "status", "--porcelain")
    assert git(repo, "rev-parse", "HEAD") != git(remote, "rev-parse", "HEAD")
    assert worker.process_event(
        Git(),
        str(repo),
        "opened",
        [str(repo / "note")],
        args(),
        OperatingSystem.LINUX,
    )
    assert git(repo, "rev-parse", "HEAD") == git(remote, "rev-parse", "HEAD")
    assert not isolated


def test_expensive_attempt_consumes_budget_before_retry(tmp_path):
    batch = worker._batch(request(tmp_path))
    state = Retry()
    assert not state.schedule(batch, Failure("timeout"), 577, started=0)
    assert state.retry_at == 877


def test_on_timeout_one_notification_includes_local_count(
    checkout, monkeypatch, isolated
):
    repo, _ = checkout
    settings = args("--git-sync-retry-window-seconds", "0")
    event = request(repo, settings)
    (repo / "note").write_text("local only\n")
    calls = []

    def timeout(batch, *, negotiate):
        calls.append(batch)
        raise subprocess.TimeoutExpired(["git", "push"], 1)

    monkeypatch.setattr(worker, "run_push", timeout)
    module = Git()
    submit(module, event)
    wait_for(lambda: not module.scheduler._active)
    assert len(calls) == len(isolated) == 1
    assert "timed out" in isolated[0]["message"]
    assert "ahead of the last known upstream: 1" in isolated[0]["message"]
    assert not (repo / ".git/demon_lucy-sync.lock").exists()


def test_duplicate_watch_events_during_push_do_not_send_again(
    checkout, monkeypatch, isolated
):
    repo, _ = checkout
    module = Git()
    entered, done = threading.Event(), threading.Event()
    calls = []
    save = worker.save_changes

    def push(batch, **kw):
        calls.append(batch)
        entered.set()
        assert done.wait(3)
        return result()

    def stage(module, batch, *a):
        saved = save(module, batch, *a)
        if batch.event_id == "duplicate":
            assert saved.ok and not saved.changed
            done.set()
        return saved

    monkeypatch.setattr(worker, "run_push", push)
    monkeypatch.setattr(worker, "save_changes", stage)
    (repo / "note").write_text("save once\n")
    submit(module, request(repo))
    assert entered.wait(2)
    submit(module, request(repo, event_id="duplicate"))
    wait_for(lambda: not module.scheduler._active)
    assert done.is_set()
    assert len(calls) == 1
    assert not isolated


def test_failed_merge_does_not_start_second_push(checkout, monkeypatch, isolated):
    repo, _ = checkout
    calls = []

    def push(*a, **kw):
        calls.append("push")
        return result(1, "[rejected] (non-fast-forward)")

    def pull(*a, failure_notifier, **kw):
        calls.append("pull")
        failure_notifier("Merge failed", "Conflict")
        return False

    monkeypatch.setattr(worker, "run_push", push)
    monkeypatch.setattr(worker, "safe_pull_merge", pull)
    module = Git()
    submit(module, request(repo))
    wait_for(lambda: not module.scheduler._active)
    assert calls == ["push", "pull"]
    assert len(isolated) == 1
    assert "Conflict" in isolated[0]["message"]


def test_cannot_write_unlocked_if_lock_creation_fails(checkout, monkeypatch, isolated):
    from demon_lucy.lib import git_state

    repo, _ = checkout
    (repo / "note").write_text("uncommitted\n")

    def fail(*args):
        raise PermissionError("read-only lock directory")

    monkeypatch.setattr(git_state, "try_create_repo_process_lock", fail)
    assert not worker.process_event(
        Git(), str(repo), "modified", [], args(), OperatingSystem.LINUX
    )
    assert git(repo, "show", "HEAD:note") == "first"
    assert not git(repo, "diff", "--cached", "--name-only")
    assert len(isolated) == 1
