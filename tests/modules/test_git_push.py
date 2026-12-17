from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from demon_lucy.lib.args.parser import parse_args
from demon_lucy.modules.git.batch_factory import make_repo_batch
from demon_lucy.modules.git.config import GIT_TEMPLATE
from demon_lucy.modules.git.executor import GitExecutor
from demon_lucy.modules.git.helpers import push_rejected_needs_pull
from demon_lucy.modules.git.push import (
    PushFailure,
    classify_push,
    push_error_text,
    run_push,
)
from demon_lucy.modules.git.types import _RepoBatch


@pytest.fixture
def batch(tmp_path: Path) -> _RepoBatch:
    work = tmp_path / "work"
    work.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ALLOW_PROTOCOL="file",
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Lucy",
        GIT_AUTHOR_EMAIL="lucy@example.invalid",
        GIT_COMMITTER_NAME="Lucy",
        GIT_COMMITTER_EMAIL="lucy@example.invalid",
        LC_ALL="C",
    )
    return make_repo_batch(
        repo_root=str(work),
        event_id="evt-001",
        event_type="modified",
        paths=[],
        args=parse_args(args=[], template=GIT_TEMPLATE),
        environment=env,
    )


def rejected(stderr="", stdout=""):
    return subprocess.CompletedProcess(["git", "push"], 1, stdout, stderr)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("non-fast-forward", PushFailure.REMOTE_CHANGED),
        ("[rejected] (fetch first)", PushFailure.REMOTE_CHANGED),
        ("remote contains work that you do not have", PushFailure.REMOTE_CHANGED),
        (
            "[remote rejected] (incorrect old value provided)",
            PushFailure.REMOTE_CHANGED,
        ),
        (
            "cannot lock ref 'refs/heads/main': is at abc but expected def",
            PushFailure.REMOTE_CHANGED,
        ),
        ("cannot lock ref 'refs/heads/main': File exists", PushFailure.BUSY),
        ("fatal: could not create .git/index.lock", PushFailure.BUSY),
        ("remote: protected branch, non-fast-forward denied", PushFailure.PERMANENT),
        ("[remote rejected] (pre-receive hook declined)", PushFailure.PERMANENT),
        ("error: RPC failed; HTTP 413 curl 22", PushFailure.PERMANENT),
        ("fatal: Authentication failed for 'https://u:pass@a/'", PushFailure.PERMANENT),
        ("git@host: Permission denied (publickey).", PushFailure.PERMANENT),
        ("ERROR: Permission to org/notes.git denied to user.", PushFailure.PERMANENT),
        ("remote: Write access to repository not granted.", PushFailure.PERMANENT),
        ("The requested URL returned error: 403", PushFailure.PERMANENT),
        ("Host key verification failed.", PushFailure.PERMANENT),
        ("fatal: No configured push destination.", PushFailure.PERMANENT),
        ("Connection refused", PushFailure.NETWORK),
        ("ssh: Could not resolve hostname forge", PushFailure.NETWORK),
        ("fatal: the remote end hung up unexpectedly", PushFailure.NETWORK),
        ("Connection closed by 127.0.0.1 port 22", PushFailure.NETWORK),
        ("The requested URL returned error: 503", PushFailure.NETWORK),
        ("unexpected failure", PushFailure.TRANSIENT),
    ],
)
def test_known_errors_do_not_probe_remote(batch, text, expected, monkeypatch):
    def unexpected_probe(*args, **kwargs):
        pytest.fail("A known failure must not start a new Git operation")

    monkeypatch.setattr(GitExecutor, "run", unexpected_probe)
    assert classify_push(rejected(text), batch) is expected


def test_upstream_and_network_policies(batch):
    missing = rejected("fatal: The current branch main has no upstream branch.")
    assert classify_push(missing, batch) is PushFailure.REMOTE_CHANGED
    batch.policy = replace(
        batch.policy,
        auto_set_upstream=False,
        pull_offline_error_markers=("no route here",),
    )
    assert classify_push(missing, batch) is PushFailure.PERMANENT
    assert classify_push(rejected("No route here"), batch) is PushFailure.NETWORK


def test_error_text_is_single_line_and_hides_credentials():
    error = rejected(
        "\x1b[31mError\x1b[0m: failed at https://user:pass@host/org?secret=user\n"
        "Authorization: Bearer anonymous\raccess_token=abc\n" + "!" * 1500,
    )
    text = push_error_text(error)
    assert text.startswith("Error: failed at <remote>")
    assert not any(
        value in text for value in ["user", "pass", "anonymous", "abc", "\n", "\r"]
    )
    assert len(text) == 1200
    assert push_error_text(rejected()) == "git push failed"


@pytest.mark.parametrize("negotiate", [True, False])
def test_push_settings_apply_only_to_this_command(
    batch, monkeypatch, caplog, negotiate
):
    caplog.set_level(logging.INFO)
    batch = replace(batch, pack_threads=3, push_nice=8)
    original = batch.environment.copy()

    def check(self, arguments, **kwargs):
        assert self.repo_root == batch.repo_root
        assert self.environment == original
        expected = ["-c", "pack.threads=3"]
        if negotiate:
            expected += ["-c", "push.negotiate=true"]
        assert arguments == [*expected, "push", "--progress", "--porcelain"]
        assert kwargs == dict(
            timeout_seconds=batch.push_timeout_seconds,
            adaptive=True,
            nice=8,
            event_id="evt-001",
        )
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(GitExecutor, "run_push", check)
    assert run_push(batch, negotiate=negotiate).returncode == 0
    assert batch.environment == original
    assert "git.push_started | id=evt-001" in caplog.text


@pytest.fixture
def peers(batch, tmp_path):
    origin = tmp_path / "remote.git"
    peer = tmp_path / "peer"

    def git(*args, cwd=batch.repo_root):
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=batch.environment,
            text=True,
            timeout=10,
            check=True,
            capture_output=True,
        ).stdout.strip()

    git("init", "--bare", "--initial-branch=main", origin)
    git("init", "--initial-branch=main")
    git("commit", "--allow-empty", "-m", "base")
    git("remote", "add", "origin", origin)
    git("push", "-u", "origin", "main")
    git("clone", origin, peer)
    git("commit", "--allow-empty", "-m", "new local commit")
    git("commit", "--allow-empty", "-m", "peer commit", cwd=peer)
    return git, peer, origin


def test_ambiguous_rejection_checks_actual_upstream(batch, peers):
    git, peer, _ = peers
    summary = "error: failed to push some refs"
    assert not push_rejected_needs_pull(summary)
    assert not push_rejected_needs_pull("[remote rejected] (pre-receive hook declined)")
    assert classify_push(rejected(summary), batch) is PushFailure.TRANSIENT

    git("push", cwd=peer)
    assert classify_push(rejected(summary), batch) is PushFailure.REMOTE_CHANGED
    git("fetch")
    assert classify_push(rejected(summary), batch) is PushFailure.REMOTE_CHANGED
    git("config", "branch.main.pushRemote", "different-remote")
    assert classify_push(rejected(summary), batch) is PushFailure.TRANSIENT


def test_ambiguous_rejection_probe_timeout_does_not_trigger_pull(batch, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", timeout=1)

    monkeypatch.setattr(GitExecutor, "run", timeout)
    assert (
        classify_push(rejected("failed to push some refs"), batch)
        is PushFailure.TRANSIENT
    )


@pytest.mark.skipif(os.name != "posix", reason="requires a shell hook")
def test_remote_race_merge_and_negotiated_retry_keep_both_commits(batch, peers):
    git, peer, origin = peers
    git("push", "origin", "HEAD:refs/heads/peer", cwd=peer)
    # Move main after Git has read its old tip. The receiver will have the
    # offered objects but cannot update the ref, as in a concurrent push.
    hook = Path(batch.repo_root) / ".git" / "hooks" / "pre-push"
    hook.write_text(
        '#!/bin/sh\ngit --git-dir="$2" update-ref refs/heads/main refs/heads/peer\n'
    )
    hook.chmod(0o755)
    first = run_push(batch, negotiate=False)
    assert first.returncode != 0
    assert classify_push(first, batch) is PushFailure.REMOTE_CHANGED
    assert git("cat-file", "-t", git("rev-parse", "HEAD"), cwd=origin) == "commit"
    assert git("rev-parse", "HEAD", cwd=origin) == git("rev-parse", "HEAD", cwd=peer)
    git("pull", "--no-rebase", "--no-edit")
    final = run_push(batch, negotiate=True)
    assert final.returncode == 0, push_error_text(final)
    assert git("rev-parse", "HEAD") == git("rev-parse", "HEAD", cwd=origin)
    assert git("rev-list", "--count", "HEAD", cwd=origin) == "4"
    assert "pack.threads" not in git("config", "--list")
    assert "push.negotiate" not in git("config", "--list")


@pytest.mark.skipif(os.name != "posix", reason="requires a shell hook")
def test_hook_rejection_never_causes_an_automatic_pull(batch, peers):
    git, _, origin = peers
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'ref rejected by server policy' >&2\nexit 1\n")
    hook.chmod(0o755)
    original = git("rev-parse", "HEAD", cwd=origin)
    result = run_push(batch, negotiate=False)
    assert result.returncode != 0
    assert classify_push(result, batch) is PushFailure.PERMANENT
    assert git("rev-parse", "HEAD", cwd=origin) == original
