from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import dataclass

from demon_lucy.lib.args.models import ParsedArgs
from demon_lucy.lib.git_state import (
    GitRepoBusyError,
    locked_git_repo,
    repo_process_lock_path,
    write_sync_success_timestamp,
)
from demon_lucy.lib.logfmt import log_record
from demon_lucy.lib.notifications import safe_notify
from demon_lucy.lib.operating_system import OperatingSystem
from demon_lucy.modules.git.batch_factory import make_repo_batch
from demon_lucy.modules.git.executor import GitExecutor, PushTimeout
from demon_lucy.modules.git.local import save_changes
from demon_lucy.modules.git.operations import git_environment, safe_pull_merge
from demon_lucy.modules.git.ops.command_ops import failure_is_index_lock
from demon_lucy.modules.git.push import (
    PushFailure,
    classify_push,
    push_error_text,
    run_push,
)
from demon_lucy.modules.git.retry import Failure, Retry
from demon_lucy.modules.git.scheduler import RepoQueue, Request
from demon_lucy.modules.git.types import _RepoBatch

logger = logging.getLogger(__name__)


def _batch(request: Request) -> _RepoBatch:
    return make_repo_batch(
        repo_root=request.repo_root,
        event_type=request.event_type,
        paths=request.paths,
        args=request.args,
        environment=git_environment(),
        event_id=request.event_id,
        changed_events=request.changed_events,
    )


def process_event(
    self,
    repo_root: str,
    event_type: str,
    paths: list[str],
    args: ParsedArgs,
    operating_system: OperatingSystem,
    run_in_background: bool = False,
    event_id: str = "",
) -> bool:
    request = Request(repo_root, event_type, paths, args, operating_system, event_id)
    if not run_in_background:
        return process_batch(
            self, _batch(request), args, operating_system=operating_system
        )

    logger.info(
        log_record("git.sync_queued", id=event_id, repo=repo_root, event=event_type)
    )
    self.scheduler.submit(request, lambda queue: _process_queue(self, queue))
    return True


def _ahead_count(batch: _RepoBatch) -> int | None:
    """Best effort only on terminal failures. Never contact the remote here."""
    try:
        count = GitExecutor(batch.repo_root, batch.environment).run(
            ["rev-list", "--count", "@{upstream}..HEAD"],
            timeout_seconds=batch.git_timeout_seconds,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = count.stdout.strip()
    if count.returncode or not text.isdecimal():
        return None
    return int(text)


def _report(batch: _RepoBatch, args: ParsedArgs, failure: Failure) -> None:
    if not failure.summary:
        # Lock contention and offline states do not need user intervention.
        logger.info(
            log_record(
                "git.sync_wait",
                id=batch.event_id,
                repo=batch.repo_root,
                reason=failure.reason,
            )
        )
        return
    ahead = _ahead_count(batch)
    logger.error(
        log_record(
            "git.sync_failed",
            ahead=ahead,
            id=batch.event_id,
            repo=batch.repo_root,
            reason=failure.reason,
            error=failure.details[:1200] or failure.summary,
        )
    )
    message = f"Repository:\n{batch.repo_root}\n\n{failure.summary}"
    if failure.details:
        message += f"\n\n{failure.details[:1200]}"
    if ahead:
        message += f"\n\nCommits ahead of the last known upstream: {ahead}"
    safe_notify(
        name=f"git-sync:{batch.repo_root}",
        message=message,
        args=args,
        use_rare_mode=True,
    )


@dataclass
class _Session:
    module: object
    batch: _RepoBatch
    args: ParsedArgs
    operating_system: OperatingSystem
    queue: RepoQueue | None = None
    needs_save: bool = True
    needs_push: bool = True
    negotiate: bool = False
    failure: Failure | None = None

    def accept(self, request: Request) -> None:
        self.batch = _batch(request)
        self.args = request.args
        self.needs_save = True

    def _record_failure(self, summary: str, details: str = "") -> None:
        if failure_is_index_lock(details):
            self.failure = Failure("index_lock_active")
        else:
            self.failure = Failure("local", summary, details)

    def _save(self) -> bool:
        batch = self.batch
        logger.info(
            log_record(
                "git.sync_started",
                id=batch.event_id,
                repo=batch.repo_root,
                event=batch.event_type,
                changed_events=batch.changed_events,
                changed_paths=len(batch.hinted_paths),
            )
        )
        result = save_changes(self.module, batch, self.args, self._record_failure)
        if not result.ok:
            self.failure = self.failure or Failure("index_lock_active")
            return False
        self.needs_save = False
        # A duplicate event after staging the same save needs no second push.
        if result.changed:
            self.needs_push = True
        return True

    def _save_during_push(self, request: Request) -> bool:
        self.accept(request)
        return self._save()

    def _merge(self) -> bool:
        batch = self.batch
        policy = batch.policy
        return safe_pull_merge(
            self.module,
            batch.repo_root,
            batch.environment,
            pull_timeout_seconds=batch.pull_timeout_seconds,
            operation_timeout_seconds=batch.git_timeout_seconds,
            autoresolve_mode=policy.autoresolve_mode,
            args=self.args,
            auto_set_upstream=policy.auto_set_upstream,
            network_probe_timeout_seconds=policy.network_probe_timeout_seconds,
            pull_offline_error_markers=list(policy.pull_offline_error_markers),
            remote_already_reached=True,
            failure_notifier=self._record_failure,
        )

    def _send(self) -> Failure | None:
        # Snapshot push options. The consumer can receive newer options while
        # this Git subprocess is reading objects from its original commit.
        batch = self.batch
        negotiate = self.negotiate
        self.needs_push = False

        def send() -> subprocess.CompletedProcess[str]:
            return run_push(batch, negotiate=negotiate)

        try:
            if self.queue is None:
                result = send()
            else:
                result = self.queue.during_push(send, self._save_during_push)
        except PushTimeout as exc:
            logger.warning(
                log_record(
                    "git.push_stalled",
                    id=batch.event_id,
                    repo=batch.repo_root,
                    reason=exc.reason,
                    stage=exc.stage,
                    sent_bytes=exc.sent_bytes,
                    elapsed_seconds=exc.elapsed_seconds,
                )
            )
            return Failure(
                "timeout",
                "Git push timed out.",
                f"Stage: {exc.stage}. Sent {exc.sent_bytes / 1048576:.1f} MiB "
                f"in {exc.elapsed_seconds:.0f} seconds. Commits are saved locally.",
            )
        except subprocess.TimeoutExpired:
            return Failure("timeout", "Git push timed out. Commits are saved locally.")

        if result.returncode == 0:
            return None
        reason = classify_push(result, batch)
        error = push_error_text(result)
        if reason in (PushFailure.NETWORK, PushFailure.BUSY):
            return Failure(reason, details=error)
        return Failure(
            reason, "Git push failed.", error, permanent=reason is PushFailure.PERMANENT
        )

    def _push(self) -> Failure | None:
        failure = self._send()
        if self.failure is not None:
            # A local write failed while pushing. Do not merge over that write.
            return self.failure
        if failure and failure.reason == PushFailure.REMOTE_CHANGED:
            if not self.batch.policy.auto_merge_on_push:
                return Failure(
                    failure.reason, failure.summary, failure.details, permanent=True
                )
            logger.info(
                log_record(
                    "git.push_retry",
                    id=self.batch.event_id,
                    repo=self.batch.repo_root,
                    reason="remote_changed",
                )
            )
            if not self._merge():
                if self.failure:
                    if not self.failure.summary:
                        return self.failure
                    return Failure(
                        "merge",
                        self.failure.summary,
                        self.failure.details,
                        permanent=True,
                    )
                return Failure("pull_wait")
            # Exactly one corrective push after a successful merge. Every
            # other retry goes through the repository's shared backoff.
            self.negotiate = True
            failure = self._send()
            if self.failure is not None:
                return self.failure
        if failure:
            return failure

        self.negotiate = False
        if not self.needs_push:
            if not write_sync_success_timestamp(self.batch.repo_root):
                logger.warning(
                    log_record(
                        "git.sync_marker_write_failed",
                        repo=self.batch.repo_root,
                        id=self.batch.event_id,
                    )
                )
            logger.info(
                log_record(
                    "git.sync_done",
                    id=self.batch.event_id,
                    repo=self.batch.repo_root,
                )
            )
        return None

    def attempt(self, *, allow_push: bool) -> Failure | None:
        self.failure = None
        repo = self.batch.repo_root
        if not repo_process_lock_path(repo):
            return Failure("invalid_repo", permanent=True)
        args = self.args
        try:
            with locked_git_repo(
                repo,
                wait_timeout_seconds=args.require(
                    "sys-git-repo-lock-wait-timeout-seconds"
                ).value,
                retry_sleep_seconds=args.require(
                    "sys-git-repo-lock-retry-sleep-seconds"
                ).value,
                stale_seconds=args.require("sys-git-repo-lock-stale-seconds").value,
                operating_system=self.operating_system,
                event_id=self.batch.event_id,
            ):
                if self.needs_save and not self._save():
                    return self.failure
                if allow_push:
                    return self._push()
                return None
        except GitRepoBusyError:
            return Failure("repo_lock_busy")
        except subprocess.TimeoutExpired:
            return Failure("timeout", "Git operation timed out.")
        except OSError as exc:
            return Failure("io", "Could not synchronize Git repository.", str(exc))


def process_batch(
    self, batch: _RepoBatch, args: ParsedArgs, *, operating_system: OperatingSystem
) -> bool:
    """Oneshot runs synchronously, with no background retries or workers."""
    session = _Session(self, batch, args, operating_system)
    failure = session.attempt(allow_push=True)
    if failure:
        _report(batch, args, failure)
        return False
    return True


def _process_queue(module, queue: RepoQueue) -> None:
    request = queue.take()
    if request is None:
        return
    session = _Session(
        module, _batch(request), request.args, request.operating_system, queue
    )
    retry = Retry(retry_at=queue.resume_at)
    session.negotiate = bool(queue.resume_at)
    while True:
        now = time.monotonic()
        allow_push = now >= retry.retry_at
        failure = session.attempt(allow_push=allow_push)
        if failure:
            session.needs_push = True
            if not session.needs_save:
                session.negotiate = True
            if not retry.schedule(
                session.batch, failure, time.monotonic(), started=now
            ):
                # Back off failed network work across bursts. A local lock
                # clearing must permit the very next save to push immediately.
                queue.resume_at = 0.0 if session.needs_save else retry.retry_at
                _report(session.batch, session.args, failure)
                return
            log_retry = (
                logger.info
                if failure.reason
                in ("repo_lock_busy", "index_lock_active", PushFailure.BUSY)
                else logger.warning
            )
            log_retry(
                log_record(
                    "git.sync_retry",
                    id=session.batch.event_id,
                    repo=session.batch.repo_root,
                    reason=failure.reason,
                    attempt=retry.failures,
                    retry_in_seconds=retry.delay,
                )
            )
        elif allow_push:
            if retry.failures:
                logger.info(
                    log_record(
                        "git.sync_recovered",
                        id=session.batch.event_id,
                        repo=session.batch.repo_root,
                        attempt=retry.failures + 1,
                    )
                )
            retry = Retry()
            queue.resume_at = 0.0

        # A new save interrupts the wait without resetting the deadline.
        # If it arrived during a cooldown, send once that cooldown expires
        # even if the user makes no further edits. The lock is free here.
        request = queue.take(wait=max(0.0, retry.retry_at - time.monotonic()))
        if request is not None:
            session.accept(request)
        elif not session.needs_push:
            return
