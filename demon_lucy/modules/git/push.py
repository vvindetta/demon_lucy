from __future__ import annotations

import logging
import re
import subprocess
from enum import StrEnum

from demon_lucy.lib.logfmt import log_record
from demon_lucy.modules.git.executor import GitExecutor, combined_output
from demon_lucy.modules.git.helpers import (
    failure_looks_like_network_issue,
    push_rejected_needs_pull,
)
from demon_lucy.modules.git.types import _RepoBatch

logger = logging.getLogger(__name__)


class PushFailure(StrEnum):
    REMOTE_CHANGED = "remote_changed"
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    NETWORK = "network"
    BUSY = "busy"


def run_push(batch: _RepoBatch, *, negotiate: bool) -> subprocess.CompletedProcess[str]:
    arguments = ["-c", f"pack.threads={batch.pack_threads}"]
    if negotiate:
        arguments.extend(["-c", "push.negotiate=true"])
    arguments.extend(["push", "--progress", "--porcelain"])
    logger.info(
        log_record(
            "git.push_started",
            id=batch.event_id,
            repo=batch.repo_root,
            pack_threads=batch.pack_threads,
            nice=batch.push_nice,
            negotiate=negotiate,
        )
    )
    return GitExecutor(batch.repo_root, batch.environment).run_push(
        arguments,
        timeout_seconds=batch.push_timeout_seconds,
        adaptive=batch.adaptive_push_timeout,
        nice=batch.push_nice,
        event_id=batch.event_id,
    )


def _diagnostics(result: subprocess.CompletedProcess[str]) -> str:
    # Git prints the destination (which can contain credentials) on both streams.
    text = re.sub(r"\b[a-zA-Z][\w+.-]{0,31}://\S+", "<remote>", combined_output(result))
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(
        r"(?i)\b(?:authorization|cookie|password|[\w-]{0,40}token|api[_-]?key)\s*[:=][^\r\n]*",
        "<redacted>",
        text,
    )
    return text


def push_error_text(result: subprocess.CompletedProcess[str]) -> str:
    text = _diagnostics(result)
    return " ".join(text.split())[:1200] or "git push failed"


def _check_rejected_branch(batch: _RepoBatch) -> PushFailure:
    """Probe an ambiguous rejection only for the current tracked branch."""
    git = GitExecutor(batch.repo_root, batch.environment)
    try:
        refs = git.run(
            [
                "for-each-ref",
                "--points-at=HEAD",
                "--format=%(HEAD)%09%(refname)%09%(upstream:remotename)"
                "%09%(upstream:remoteref)%09%(push:remotename)%09%(push:remoteref)",
                "refs/heads",
            ],
            timeout_seconds=batch.git_timeout_seconds,
        )
        current = next(
            (line for line in refs.stdout.splitlines() if line.startswith("*\t")), ""
        )
        fields = current.split("\t")
        if refs.returncode or len(fields) != 6:
            return PushFailure.TRANSIENT
        _, branch, remote, upstream, push_remote, push_ref = fields
        if not remote or remote != push_remote or upstream != (push_ref or branch):
            return PushFailure.TRANSIENT
        # Query exactly this upstream. Never treat text from an error as a URL.
        head = git.run(
            ["ls-remote", "--exit-code", "--refs", "--", remote, upstream],
            timeout_seconds=batch.pull_timeout_seconds,
        )
        if head.returncode:
            return PushFailure.TRANSIENT
        oid, _, ref = head.stdout.strip().partition("\t")
        if ref != upstream or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            return PushFailure.TRANSIENT
        ancestor = git.run(
            ["merge-base", "--is-ancestor", oid, "HEAD"],
            timeout_seconds=batch.git_timeout_seconds,
        )
    except (OSError, subprocess.TimeoutExpired):
        return PushFailure.TRANSIENT
    if ancestor.returncode == 1 or "not a valid commit name" in ancestor.stderr.lower():
        # The remote head has diverged or has not been fetched yet.
        return PushFailure.REMOTE_CHANGED
    return PushFailure.TRANSIENT


def classify_push(
    result: subprocess.CompletedProcess[str], batch: _RepoBatch
) -> PushFailure:
    output = _diagnostics(result).lower()
    if "no upstream branch" in output or "set the remote as upstream" in output:
        if batch.policy.auto_set_upstream:
            return PushFailure.REMOTE_CHANGED
        return PushFailure.PERMANENT
    if any(
        marker in output
        for marker in (
            "authentication failed",
            "permission denied",
            "denied to ",
            "write access to repository not granted",
            "access denied",
            "could not read username",
            "could not read password",
            "host key verification failed",
            "ssl certificate problem",
            "repository not found",
            "does not appear to be a git repository",
            "no configured push destination",
            "not allowed to push",
            "protected branch",
            "hook declined",
            "hook failed",
            "exceeds the file size limit",
            "file size exceeds",
            "pack exceeds maximum allowed size",
            "repository rule violations",
        )
    ) or re.search(r"(?:http|error:)\s*(?:401|403|404|413)\b", output):
        return PushFailure.PERMANENT
    if failure_looks_like_network_issue(
        output, batch.policy.pull_offline_error_markers
    ) or re.search(r"(?:http|error:)\s*(?:408|429|5\d\d)\b", output):
        return PushFailure.NETWORK
    if push_rejected_needs_pull(output):
        return PushFailure.REMOTE_CHANGED
    if "index.lock" in output or "cannot lock ref" in output:
        return PushFailure.BUSY
    if "rejected" in output or "failed to push some refs" in output:
        return _check_rejected_branch(batch)
    return PushFailure.TRANSIENT
