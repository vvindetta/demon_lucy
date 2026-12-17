from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from demon_lucy.lib.path import (
    canonical_path,
    find_parent_git_repo,
    path_is_inside,
    path_matches_selector,
)
from demon_lucy.modules.abstract_module import Context

from demon_lucy.modules.archive import notify
from demon_lucy.modules.archive.types import ArchiveRequest


def is_ignored_path(ctx: Context, path_value: str, *, role: str) -> bool:
    for selector in ctx.args.require("archive-ignore-paths").value:
        if path_matches_selector(path_value, selector):
            notify.skip(
                ctx, "ignored_path", role=role, target=path_value, selector=selector
            )
            return True
    return False


def selector_has_parent_reference(selector: str) -> bool:
    separators = [os.sep]
    if os.altsep:
        separators.append(os.altsep)

    normalized = selector
    for separator in separators:
        normalized = normalized.replace(separator, os.sep)

    return any(part == ".." for part in normalized.split(os.sep))


def _watch_root(resolved: str, roots: tuple[str, ...]) -> str | None:
    # Both sides are already canonical. A nested watch owns its own events.
    path = Path(resolved)
    return max(
        (root for root in roots if path.is_relative_to(root)), key=len, default=None
    )


@dataclass(frozen=True)
class ArchiveEvent:
    path: str
    roots: tuple[str, ...]
    watch_root: str | None

    @cached_property
    def base_dir(self) -> str:
        # Preserve the existing relative-selector base, including oneshot.
        return os.path.dirname(self.path)

    @cached_property
    def allowed_root(self) -> str:
        return find_parent_git_repo(self.path) or self.base_dir


def archive_event(ctx: Context) -> ArchiveEvent | None:
    original = notify.event_path(ctx)
    if is_ignored_path(ctx, ctx.path, role="event"):
        return None
    # A preceding module may have renamed a real note. Inspect the original
    # entry for links, but use the current name to check type and existence.
    if original != ctx.path and os.path.islink(original):
        notify.skip(ctx, "symlink", target=ctx.path)
        return None
    resolved = canonical_path(ctx.path)
    roots = tuple(
        canonical_path(root)
        for root in ctx.args.require("sys-watch-paths").value
        if root
    )
    root = _watch_root(resolved, roots)
    if roots and root is None:
        if ctx.run_mode == "daemon":
            notify.skip(ctx, "event_outside_watch_roots", target=resolved)
        else:
            notify.security_block(
                ctx, reason="event_outside_watch_roots", role="event", target=resolved
            )
        return None
    try:
        info = os.lstat(ctx.path)
    except (FileNotFoundError, NotADirectoryError):
        notify.skip(ctx, "event_missing")
        return None
    except OSError as exc:
        notify.operation_failed(
            ctx, reason="event_stat_failed", target=ctx.path, error=exc
        )
        return None
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        notify.skip(ctx, "symlink", target=resolved)
        return None
    directory_run = ctx.run_mode == "oneshot" and stat.S_ISDIR(info.st_mode)
    if not directory_run and not stat.S_ISREG(info.st_mode):
        notify.skip(ctx, "not_regular_file")
        return None
    return ArchiveEvent(resolved, roots, root)


def source_allowed_root(
    ctx: Context,
    request: ArchiveRequest,
    event: ArchiveEvent,
) -> str | None:
    selector = request.src_selector.strip()
    if (
        not selector
        or selector.startswith("~")
        or (not os.path.isabs(selector) and selector_has_parent_reference(selector))
    ):
        return event.allowed_root  # resolve_safe_selector reports invalid selectors.

    source = canonical_path(os.path.join(event.base_dir, selector))
    root = _watch_root(source, event.roots)
    if ctx.run_mode == "daemon" and not request.force and event.roots:
        if root is None:
            notify.security_block(
                ctx,
                reason="outside_allowed_root",
                role="src",
                request=request,
                target=source,
                allowed_root=event.watch_root,
            )
            return None
        if (
            root != event.watch_root
            and not ctx.args.require("archive-cross-watch-roots").value
        ):
            notify.skip(ctx, "different_watch_root", target=source, flag=request.flag)
            return None

    if (
        not os.path.isabs(selector)
        or not root
        or Path(source).is_relative_to(event.allowed_root)
    ):
        return event.allowed_root
    return find_parent_git_repo(source) or root


def archive_config_path(ctx: Context) -> str | None:
    config_path: str = ctx.args.require("sys-config-path").value
    config_path = config_path.strip()
    if not config_path:
        return None
    return canonical_path(config_path)


def same_path_or_file(left_path: str, right_path: str) -> bool:
    if canonical_path(left_path) == canonical_path(right_path):
        return True
    try:
        return os.path.samefile(left_path, right_path)
    except OSError:
        return False


def rejects_config_path(ctx: Context, *path_values: str) -> bool:
    config_path = archive_config_path(ctx)
    if not config_path:
        return False
    return any(same_path_or_file(path_value, config_path) for path_value in path_values)


def event_base_dir(ctx: Context) -> str:
    return os.path.dirname(canonical_path(ctx.path))


def dest_flag_for_request(request: ArchiveRequest) -> str:
    if request.route == "global":
        return "--archive-global-dest-path"
    return request.flag


def resolve_safe_selector(
    ctx: Context,
    request: ArchiveRequest,
    *,
    selector: str,
    base_dir: str,
    allowed_root: str,
    role: str,
    flag: str,
) -> str | None:
    raw_selector = selector.strip()
    if not raw_selector:
        notify.invalid_rule(
            ctx,
            flag=flag,
            request=request,
            reason="empty_selector",
            role=role,
        )
        return None
    if raw_selector.startswith("~"):
        notify.security_block(
            ctx,
            reason="home_selector_rejected",
            request=request,
            role=role,
            flag=flag,
            selector=raw_selector,
            allowed_root=allowed_root,
        )
        return None

    expanded_selector = os.path.expanduser(raw_selector)
    if not os.path.isabs(expanded_selector) and selector_has_parent_reference(
        expanded_selector
    ):
        notify.security_block(
            ctx,
            reason="parent_selector_rejected",
            request=request,
            role=role,
            flag=flag,
            selector=raw_selector,
            allowed_root=allowed_root,
        )
        return None

    candidate_path = (
        os.path.abspath(expanded_selector)
        if os.path.isabs(expanded_selector)
        else os.path.abspath(os.path.join(base_dir, expanded_selector))
    )
    if is_ignored_path(ctx, candidate_path, role=role):
        return None
    if os.path.islink(candidate_path):
        notify.security_block(
            ctx,
            reason="symlink_path_rejected",
            request=request,
            role=role,
            flag=flag,
            selector=raw_selector,
            target=candidate_path,
            allowed_root=allowed_root,
        )
        return None

    resolved_path = canonical_path(candidate_path)
    if not path_is_inside(resolved_path, allowed_root):
        notify.security_block(
            ctx,
            reason="outside_allowed_root",
            request=request,
            role=role,
            flag=flag,
            selector=raw_selector,
            target=resolved_path,
            allowed_root=allowed_root,
        )
        return None
    return resolved_path


def resolve_source_path(
    ctx: Context,
    request: ArchiveRequest,
    *,
    base_dir: str,
    allowed_root: str,
) -> str | None:
    src_path = resolve_safe_selector(
        ctx,
        request,
        selector=request.src_selector,
        base_dir=base_dir,
        allowed_root=allowed_root,
        role="src",
        flag=request.flag,
    )
    if not src_path:
        return None
    if rejects_config_path(ctx, src_path):
        notify.security_block(
            ctx,
            reason="config_path_rejected",
            role="src",
            request=request,
            target=src_path,
        )
        return None
    return src_path


def global_base_dir(src_path: str) -> str:
    repo_root = find_parent_git_repo(src_path)
    if repo_root:
        return canonical_path(repo_root)
    return os.path.dirname(canonical_path(src_path))


def resolve_text_dest_path(
    ctx: Context,
    request: ArchiveRequest,
    *,
    src_path: str,
    base_dir: str,
    allowed_root: str,
) -> str | None:
    if request.route == "pair":
        if not request.dest_selector:
            return None
        dest_selector = request.dest_selector
        dest_base_dir = base_dir
    elif request.route == "local":
        src_dir = os.path.dirname(src_path)
        archive_dir = os.path.join(src_dir, ".archive")
        dest_selector = (
            os.path.join(".archive", "archive.md")
            if os.path.isdir(archive_dir)
            else "archive.md"
        )
        dest_base_dir = src_dir
    elif request.route == "global":
        dest_selector = ctx.args.require("archive-global-dest-path").value.strip()
        if not dest_selector:
            dest_selector = "archive.md"
        dest_base_dir = global_base_dir(src_path)
    else:
        return None

    dest_path = resolve_safe_selector(
        ctx,
        request,
        selector=dest_selector,
        base_dir=dest_base_dir,
        allowed_root=allowed_root,
        role="dest",
        flag=dest_flag_for_request(request),
    )
    if not dest_path:
        return None
    if src_path == dest_path:
        notify.invalid_rule(
            ctx,
            flag=dest_flag_for_request(request),
            reason="src_dest_same_path",
            request=request,
            src=src_path,
            dest=dest_path,
        )
        return None
    if rejects_config_path(ctx, dest_path):
        notify.security_block(
            ctx,
            reason="config_path_rejected",
            role="dest",
            flag=dest_flag_for_request(request),
            target=dest_path,
            request=request,
        )
        return None
    return dest_path


def resolve_dest_dir(
    ctx: Context,
    request: ArchiveRequest,
    *,
    src_path: str,
    base_dir: str,
    allowed_root: str,
) -> str | None:
    if request.route == "pair":
        if not request.dest_selector:
            return None
        dest_selector = request.dest_selector
        dest_base_dir = base_dir
    elif request.route == "local":
        dest_selector = ".archive"
        dest_base_dir = os.path.dirname(src_path)
    elif request.route == "global":
        dest_selector = ctx.args.require("archive-global-dest-path").value.strip()
        if not dest_selector:
            dest_selector = ".archive"
        dest_base_dir = global_base_dir(src_path)
    else:
        return None

    dest_dir = resolve_safe_selector(
        ctx,
        request,
        selector=dest_selector,
        base_dir=dest_base_dir,
        allowed_root=allowed_root,
        role="dest_dir",
        flag=dest_flag_for_request(request),
    )
    if not dest_dir:
        return None
    if rejects_config_path(ctx, dest_dir):
        notify.security_block(
            ctx,
            reason="config_path_rejected",
            role="dest_dir",
            flag=dest_flag_for_request(request),
            target=dest_dir,
            request=request,
        )
        return None
    if os.path.exists(dest_dir):
        if os.path.islink(dest_dir) or not os.path.isdir(dest_dir):
            notify.security_block(
                ctx,
                reason="dest_dir_not_directory",
                request=request,
                role="dest_dir",
                flag=dest_flag_for_request(request),
                target=dest_dir,
            )
            return None
        return canonical_path(dest_dir)

    try:
        os.makedirs(dest_dir, exist_ok=True)
    except OSError:
        notify.operation_failed(
            ctx,
            reason="create_dest_dir_failed",
            request=request,
            target=dest_dir,
        )
        return None

    if os.path.islink(dest_dir) or not os.path.isdir(dest_dir):
        notify.security_block(
            ctx,
            reason="dest_dir_not_directory",
            request=request,
            role="dest_dir",
            flag=dest_flag_for_request(request),
            target=dest_dir,
        )
        return None
    resolved_dir = canonical_path(dest_dir)
    if not path_is_inside(resolved_dir, allowed_root):
        notify.security_block(
            ctx,
            reason="outside_allowed_root",
            role="dest_dir",
            request=request,
            flag=dest_flag_for_request(request),
            target=resolved_dir,
            allowed_root=allowed_root,
        )
        return None
    return resolved_dir
