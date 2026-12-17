from __future__ import annotations

import logging
import subprocess
import threading
import time
from typing import Callable, NamedTuple

from demon_lucy.lib.args.models import ParsedArgs
from demon_lucy.lib.logfmt import log_record
from demon_lucy.lib.notifications import safe_notify
from demon_lucy.modules.git.commit_message import (
    GitChange,
    build_commit_message,
    changes_from_staged_diff,
)
from demon_lucy.modules.git.helpers import parse_porcelain_paths
from demon_lucy.modules.git.operations import (
    abort_merge_safely,
    merge_in_progress,
    resolve_merge_conflicts_with_fallback,
    run_git,
)
from demon_lucy.modules.git.ops import command_ops
from demon_lucy.modules.git.types import MergeAutoresolveMode, _RepoBatch

logger = logging.getLogger(__name__)


_INDEX_LOCK_ERROR_LOG_GUARD = threading.Lock()
_INDEX_LOCK_ERROR_LAST_LOG_TS: dict[str, float] = {}
_INDEX_LOCK_ERROR_LOG_MIN_INTERVAL_SECONDS = 30.0
_CORRUPTED_INDEX_ERROR_MARKERS = (
    "index file smaller than expected",
    "index file corrupt",
    "fatal: .git/index:",
)

SyncFailureNotifier = Callable[[str, str], None]


def _notify_git_sync_issue(
    repo_root: str,
    summary_text: str,
    args: ParsedArgs,
    details_text: str = "",
    failure_notifier: SyncFailureNotifier | None = None,
) -> None:
    if failure_notifier is not None:
        failure_notifier(summary_text, details_text)
        return

    message_text = f"Repository:\n{repo_root}\n\n{summary_text}"
    if details_text:
        message_text += f"\n\nDetails:\n{details_text[:1200]}"
    safe_notify(
        name=f"git-sync:{repo_root}",
        message=message_text,
        args=args,
        use_rare_mode=True,
    )


def _log_sync_failure(
    action: str,
    *,
    failure_notifier: SyncFailureNotifier | None,
    **fields,
) -> None:
    log_method = logger.warning if failure_notifier is not None else logger.error
    log_method(log_record(action, **fields))


def _should_log_index_lock_error(repo_root: str) -> bool:
    now_mono_seconds = time.monotonic()
    with _INDEX_LOCK_ERROR_LOG_GUARD:
        last_logged = _INDEX_LOCK_ERROR_LAST_LOG_TS.get(repo_root)
        if (
            last_logged is not None
            and now_mono_seconds - last_logged
            < _INDEX_LOCK_ERROR_LOG_MIN_INTERVAL_SECONDS
        ):
            return False
        _INDEX_LOCK_ERROR_LAST_LOG_TS[repo_root] = now_mono_seconds
        return True


def _looks_like_corrupted_index(error_text: str) -> bool:
    normalized = (error_text or "").strip().lower()
    if not normalized:
        return False
    return any(marker in normalized for marker in _CORRUPTED_INDEX_ERROR_MARKERS)


def _attempt_rebuild_git_index(
    self,
    repo_root: str,
    environment: dict[str, str],
    git_timeout_seconds: float,
    failure_notifier: SyncFailureNotifier | None = None,
) -> bool:
    logger.warning(
        log_record("git.index_recovery_start", reason="corrupted_index", repo=repo_root)
    )
    try:
        reset_result = run_git(
            self,
            repo_root,
            ["reset", "--mixed", "-q"],
            environment,
            timeout_seconds=git_timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        _log_sync_failure(
            "git.index_recovery_failed",
            failure_notifier=failure_notifier,
            reason="timeout",
            repo=repo_root,
        )
        return False

    if reset_result.returncode == 0:
        logger.warning(log_record("git.index_recovery_done", repo=repo_root))
        return True

    reset_error = (
        reset_result.stderr or reset_result.stdout or "git reset failed"
    ).strip()
    _log_sync_failure(
        "git.index_recovery_failed",
        failure_notifier=failure_notifier,
        repo=repo_root,
        error=reset_error[:1200],
    )
    return False


def _ensure_merge_state_clean(
    self,
    repo_root: str,
    environment: dict[str, str],
    git_timeout_seconds: float,
    autoresolve_mode: MergeAutoresolveMode,
    args: ParsedArgs,
    failure_notifier: SyncFailureNotifier | None = None,
) -> bool:
    if not merge_in_progress(self, repo_root, environment, git_timeout_seconds):
        return True

    resolved = resolve_merge_conflicts_with_fallback(
        self,
        repo_root,
        environment,
        git_timeout_seconds,
        autoresolve_mode=autoresolve_mode,
        failure_is_deferred=failure_notifier is not None,
    )
    if resolved:
        return True

    abort_ok = abort_merge_safely(
        self=self,
        repo_root=repo_root,
        environment=environment,
        timeout_seconds=git_timeout_seconds,
        failure_is_deferred=failure_notifier is not None,
    )
    if not abort_ok:
        rebuilt = _attempt_rebuild_git_index(
            self=self,
            repo_root=repo_root,
            environment=environment,
            git_timeout_seconds=git_timeout_seconds,
            failure_notifier=failure_notifier,
        )
        if rebuilt:
            abort_ok = abort_merge_safely(
                self=self,
                repo_root=repo_root,
                environment=environment,
                timeout_seconds=git_timeout_seconds,
                failure_is_deferred=failure_notifier is not None,
            )
            if abort_ok:
                logger.warning(
                    log_record(
                        "git.merge_abort_done", after="index_recovery", repo=repo_root
                    )
                )
    abort_note = "" if abort_ok else " Merge abort failed or timed out."
    _log_sync_failure(
        "git.merge_unfinished",
        failure_notifier=failure_notifier,
        autoresolve="failed",
        abort="failed" if not abort_ok else "done",
        repo=repo_root,
    )
    _notify_git_sync_issue(
        repo_root=repo_root,
        summary_text=f"Found unfinished merge; auto-resolve failed; merge aborted.{abort_note}",
        args=args,
        failure_notifier=failure_notifier,
    )
    return False


def _stage_and_collect_changes(
    self,
    repo_root: str,
    environment: dict[str, str],
    git_timeout_seconds: float,
    args: ParsedArgs,
    failure_notifier: SyncFailureNotifier | None = None,
) -> tuple[bool, str, list[str]]:
    recovered_index = False
    while True:
        try:
            add_result = run_git(
                self,
                repo_root,
                ["add", "-A"],
                environment,
                timeout_seconds=git_timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            _log_sync_failure(
                "git.stage_failed",
                failure_notifier=failure_notifier,
                reason="timeout",
                repo=repo_root,
            )
            _notify_git_sync_issue(
                repo_root=repo_root,
                summary_text="git add timed out.",
                args=args,
                failure_notifier=failure_notifier,
            )
            return False, "", []

        if add_result.returncode == 0:
            break

        add_error = (add_result.stderr or add_result.stdout or "git add failed").strip()
        if command_ops.failure_is_index_lock(add_error):
            if _should_log_index_lock_error(repo_root):
                logger.info(
                    log_record(
                        "git.sync_skip",
                        reason="index_lock_active",
                        stage="add",
                        repo=repo_root,
                    )
                )
            return False, "", []

        if not recovered_index and _looks_like_corrupted_index(add_error):
            recovered_index = _attempt_rebuild_git_index(
                self=self,
                repo_root=repo_root,
                environment=environment,
                git_timeout_seconds=git_timeout_seconds,
                failure_notifier=failure_notifier,
            )
            if recovered_index:
                continue

        _log_sync_failure(
            "git.stage_failed",
            failure_notifier=failure_notifier,
            repo=repo_root,
            error=add_error[:1200],
        )
        _notify_git_sync_issue(
            repo_root=repo_root,
            summary_text="git add failed.",
            args=args,
            details_text=add_error,
            failure_notifier=failure_notifier,
        )
        return False, "", []

    try:
        status_result = run_git(
            self,
            repo_root,
            ["status", "--porcelain"],
            environment,
            timeout_seconds=git_timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        _log_sync_failure(
            "git.status_failed",
            failure_notifier=failure_notifier,
            reason="timeout",
            repo=repo_root,
        )
        _notify_git_sync_issue(
            repo_root=repo_root,
            summary_text="git status timed out.",
            args=args,
            failure_notifier=failure_notifier,
        )
        return False, "", []

    if status_result.returncode != 0:
        status_error = (
            status_result.stderr or status_result.stdout or "git status failed"
        ).strip()
        _log_sync_failure(
            "git.status_failed",
            failure_notifier=failure_notifier,
            repo=repo_root,
            error=status_error[:1200],
        )
        _notify_git_sync_issue(
            repo_root=repo_root,
            summary_text="git status failed.",
            args=args,
            details_text=status_error,
            failure_notifier=failure_notifier,
        )
        return False, "", []

    porcelain_text = (status_result.stdout or "").strip()
    return True, porcelain_text, parse_porcelain_paths(porcelain_text)


def _collect_staged_changes_for_commit_message(
    self,
    repo_root: str,
    environment: dict[str, str],
    git_timeout_seconds: float,
) -> list[GitChange]:
    try:
        name_status_result = run_git(
            self,
            repo_root,
            ["diff", "--cached", "--name-status", "-z"],
            environment,
            timeout_seconds=git_timeout_seconds,
        )
        numstat_result = run_git(
            self,
            repo_root,
            ["diff", "--cached", "--numstat", "-z"],
            environment,
            timeout_seconds=git_timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        logger.info(
            log_record(
                "git.commit_message_fallback",
                reason="diff_timeout",
                repo=repo_root,
            )
        )
        return []

    if name_status_result.returncode != 0 or numstat_result.returncode != 0:
        details = (
            name_status_result.stderr
            or numstat_result.stderr
            or name_status_result.stdout
            or numstat_result.stdout
            or "git diff failed"
        ).strip()
        logger.info(
            log_record(
                "git.commit_message_fallback",
                reason="diff_failed",
                repo=repo_root,
                error=details[:1200],
            )
        )
        return []

    return changes_from_staged_diff(
        name_status_z=name_status_result.stdout or "",
        numstat_z=numstat_result.stdout or "",
        repo_root=repo_root,
    )


def _commit_if_needed(
    self,
    batch: _RepoBatch,
    repo_root: str,
    environment: dict[str, str],
    git_timeout_seconds: float,
    porcelain_text: str,
    changed_paths: list[str],
    args: ParsedArgs,
    failure_notifier: SyncFailureNotifier | None = None,
) -> bool:
    if not porcelain_text:
        return True

    try:
        staged_result = run_git(
            self,
            repo_root,
            ["diff", "--cached", "--quiet", "--exit-code"],
            environment,
            timeout_seconds=git_timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        staged_result = None
        logger.warning(
            log_record(
                "git.commit_check_failed",
                reason="timeout",
                repo=repo_root,
            )
        )

    if staged_result is not None and staged_result.returncode == 0:
        logger.info(
            log_record(
                "git.commit_skip",
                reason="no_staged_changes",
                repo=repo_root,
            )
        )
        return True
    if staged_result is not None and staged_result.returncode not in {0, 1}:
        check_error = (staged_result.stderr or staged_result.stdout or "").strip()
        logger.warning(
            log_record(
                "git.commit_check_failed",
                reason="git_diff_failed",
                repo=repo_root,
                error=check_error[:1200],
            )
        )

    staged_changes = _collect_staged_changes_for_commit_message(
        self=self,
        repo_root=repo_root,
        environment=environment,
        git_timeout_seconds=git_timeout_seconds,
    )
    commit_message = build_commit_message(
        batch,
        changed_paths,
        changes=staged_changes,
    )
    try:
        commit_result = run_git(
            self,
            repo_root,
            commit_message.to_git_args(),
            environment,
            timeout_seconds=git_timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        _log_sync_failure(
            "git.commit_failed",
            failure_notifier=failure_notifier,
            reason="timeout",
            repo=repo_root,
        )
        _notify_git_sync_issue(
            repo_root=repo_root,
            summary_text="git commit timed out.",
            args=args,
            failure_notifier=failure_notifier,
        )
        return False

    if commit_result.returncode == 0:
        logger.info(
            log_record(
                "git.commit_done",
                id=batch.event_id,
                repo=repo_root,
                changed_paths=len(staged_changes) or len(changed_paths),
                changed_events=batch.changed_events,
            )
        )
        return True

    combined_output = (
        ((commit_result.stderr or "") + "\n" + (commit_result.stdout or ""))
        .strip()
        .lower()
    )
    if (
        "nothing to commit" in combined_output
        or "nothing added to commit" in combined_output
    ):
        logger.info(
            log_record(
                "git.commit_skip",
                reason="staged_changes_consumed",
                repo=repo_root,
            )
        )
        return True

    commit_error = (
        commit_result.stderr or commit_result.stdout or "git commit failed"
    ).strip()
    _log_sync_failure(
        "git.commit_failed",
        failure_notifier=failure_notifier,
        repo=repo_root,
        error=commit_error[:1200],
    )
    _notify_git_sync_issue(
        repo_root=repo_root,
        summary_text="git commit failed.",
        args=args,
        details_text=commit_error,
        failure_notifier=failure_notifier,
    )
    return False


class LocalResult(NamedTuple):
    ok: bool
    changed: bool


def save_changes(
    module,
    batch: _RepoBatch,
    args: ParsedArgs,
    failure_notifier: SyncFailureNotifier,
) -> LocalResult:
    """Only the local phase writes the index, even during an active push."""
    if not _ensure_merge_state_clean(
        module,
        batch.repo_root,
        batch.environment,
        batch.git_timeout_seconds,
        batch.policy.autoresolve_mode,
        args,
        failure_notifier,
    ):
        return LocalResult(False, False)
    ok, status, paths = _stage_and_collect_changes(
        module,
        batch.repo_root,
        batch.environment,
        batch.git_timeout_seconds,
        args,
        failure_notifier,
    )
    committed = ok and _commit_if_needed(
        module,
        batch,
        batch.repo_root,
        batch.environment,
        batch.git_timeout_seconds,
        status,
        paths,
        args,
        failure_notifier,
    )
    return LocalResult(committed, bool(status))
