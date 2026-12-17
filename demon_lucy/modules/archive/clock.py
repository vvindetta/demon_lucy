from __future__ import annotations

import os
import stat
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from demon_lucy.lib.file_time import (
    content_change_timestamp,
    git_last_commit_timestamp,
)
from demon_lucy.lib.path import (
    find_parent_git_repo,
    git_common_dir_for_repo_root,
    git_dir_for_repo_root,
)
from demon_lucy.modules.abstract_module import Context
from demon_lucy.modules.archive import notify, storage
from demon_lucy.modules.archive.types import ArchiveRequest

_CACHE_LIMIT = 128
_RECHECK_SECONDS = 60


def _file_stamp(path: Path) -> storage.FileStamp | None:
    try:
        return storage.file_stamp(path.stat())
    except FileNotFoundError:
        return None


def _git_files(src_path: str) -> tuple[Path, ...]:
    """Identify the worktree index and the refs that determine its HEAD."""
    repo = find_parent_git_repo(src_path)
    if not repo:
        return ()
    git_dir = git_dir_for_repo_root(repo)
    common_dir = git_common_dir_for_repo_root(repo)
    if not git_dir or not common_dir:
        return ()
    worktree = Path(git_dir)
    common = Path(common_dir)
    head = worktree / "HEAD"
    files = [head, worktree / "index"]
    marker = Path(repo) / ".git"
    if marker.is_file():
        files.extend((marker, worktree / "commondir"))
    with head.open("rb") as stream:
        value = os.fsdecode(stream.read(4096)).strip()
    if value.startswith("ref: "):
        ref = value[5:]
        if not ref.startswith("refs/heads/") or ".." in Path(ref).parts:
            return ()
        files.extend((common / ref, common / "packed-refs"))
    return tuple(files)


@dataclass(frozen=True)
class _FreshSource:
    due_at: float
    expires: float
    stamps: dict[Path, storage.FileStamp | None]

    def unchanged(self) -> bool:
        if time.monotonic() >= self.expires or time.time() >= self.due_at:
            return False
        try:
            return all(
                _file_stamp(path) == stamp for path, stamp in self.stamps.items()
            )
        except OSError:
            return False


class ActivityCache:
    """A cache hit can only defer work. Always recheck before archiving."""

    def __init__(self) -> None:
        self._fresh = OrderedDict[tuple[str, ArchiveRequest], _FreshSource]()

    def eligible_source(
        self, ctx: Context, src_path: str, request: ArchiveRequest
    ) -> storage.FileStamp | None:
        filesystem = ctx.args.require("archive-force-filesystem-mtime").value
        cacheable = (
            ctx.run_mode == "daemon"
            and not request.force
            and not filesystem
            and request.idle_hours > 0
        )
        key = (src_path, request)
        if cacheable:
            cached = self._fresh.pop(key, None)
            if cached and cached.unchanged():
                self._fresh[key] = cached
                return None

        try:
            info = os.lstat(src_path)
        except (FileNotFoundError, NotADirectoryError):
            if request.force:
                notify.operation_failed(
                    ctx, request=request, reason="read_source_failed", target=src_path
                )
            return None
        except OSError as exc:
            notify.operation_failed(
                ctx,
                request=request,
                reason="source_stat_failed",
                target=src_path,
                error=exc,
            )
            return None
        if not stat.S_ISREG(info.st_mode):
            notify.security_block(
                ctx,
                request=request,
                reason="source_not_regular",
                role="src",
                target=src_path,
            )
            return None
        if info.st_size == 0:
            return None
        stamp = storage.file_stamp(info)
        if request.force:
            return stamp

        last_activity = content_change_timestamp(src_path, force_filesystem=filesystem)
        if last_activity is None:
            return None
        due_at = last_activity + max(0.0, request.idle_hours) * 3600.0
        if time.time() >= due_at:
            return stamp
        if cacheable:
            try:
                git_files = _git_files(src_path)
                if git_files:
                    stamps = {path: _file_stamp(path) for path in git_files}
                    stamps[Path(src_path)] = stamp
                    self._fresh[key] = _FreshSource(
                        due_at, time.monotonic() + _RECHECK_SECONDS, stamps
                    )
                    if len(self._fresh) > _CACHE_LIMIT:
                        self._fresh.popitem(last=False)
            except (OSError, ValueError):
                # A disappearing ref or unavailable Git metadata disables reuse.
                pass
        return None


def archive_entry_timestamp(ctx: Context, src_path: str) -> float | None:
    if ctx.args.require("archive-force-filesystem-mtime").value:
        return None
    return git_last_commit_timestamp(src_path)


def archive_entry_date(timestamp_value: float | None) -> date:
    if timestamp_value is None:
        return datetime.now().date()
    from datetime import datetime as real_datetime

    return real_datetime.fromtimestamp(timestamp_value).date()
