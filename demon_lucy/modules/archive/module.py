from __future__ import annotations

import logging
import os

from demon_lucy.lib.args.models import Template
from demon_lucy.lib.date_sections import format_date_section_header
from demon_lucy.lib.dynamic_blocks.parser import partition_dynamic_blocks
from demon_lucy.lib.logfmt import log_record
from demon_lucy.lib.operating_system import OperatingSystem
from demon_lucy.modules.abstract_module import (
    AbstractModule,
    Context,
    ModuleResult,
    System,
)

from demon_lucy.modules.archive import clock, notify, paths, requests, storage
from demon_lucy.modules.archive.constants import ARCHIVE_TEMPLATE
from demon_lucy.modules.archive.types import ArchiveOutputMode, ArchiveRequest

logger = logging.getLogger(__name__)


class Archive(AbstractModule):
    name: str = "archive"
    priority: int = 25
    template: Template = ARCHIVE_TEMPLATE

    def __init__(self) -> None:
        self._activity = clock.ActivityCache()

    def _read_source_content(
        self,
        ctx: Context,
        request: ArchiveRequest,
        src_path: str,
        operating_system: OperatingSystem,
    ) -> tuple[str, str] | None:
        src_text = storage.read_text_no_follow(
            src_path,
            operating_system=operating_system,
        )
        if src_text is None:
            if os.path.islink(src_path):
                notify.security_block(
                    ctx,
                    reason="source_symlink_rejected",
                    role="src",
                    request=request,
                    target=src_path,
                )
            elif storage.has_multiple_hard_links(src_path):
                notify.security_block(
                    ctx,
                    reason="source_hardlink_rejected",
                    role="src",
                    request=request,
                    target=src_path,
                )
            else:
                notify.operation_failed(
                    ctx,
                    reason="read_source_failed",
                    request=request,
                    target=src_path,
                )
            return None

        try:
            archive_text, retained_source = partition_dynamic_blocks(src_text)
        except ValueError as exc:
            notify.operation_failed(
                ctx,
                reason="invalid_dynamic_blocks",
                request=request,
                target=src_path,
                error=exc,
            )
            return None

        body = storage.normalize_archive_body(archive_text, max_blank_lines=3)
        if not body:
            return None
        return body, retained_source

    def _archive_text(
        self,
        ctx: Context,
        request: ArchiveRequest,
        *,
        src_path: str,
        body: str,
        timestamp: float | None,
        base_dir: str,
        allowed_root: str,
        operating_system: OperatingSystem,
    ) -> tuple[str, bool] | None:
        dest_path = paths.resolve_text_dest_path(
            ctx,
            request,
            src_path=src_path,
            base_dir=base_dir,
            allowed_root=allowed_root,
        )
        if not dest_path:
            return None

        date_prefix = ctx.args.require("archive-date-prefix").value
        date_suffix = ctx.args.require("archive-date-suffix").value
        entry_date = clock.archive_entry_date(timestamp)
        header_line = format_date_section_header(
            entry_date,
            prefix=date_prefix,
            suffix=date_suffix,
        )
        append_ok, appended = storage.write_text_archive_entry(
            dest_path=dest_path,
            header_line=header_line,
            body=body,
            prefix=date_prefix,
            suffix=date_suffix,
            operating_system=operating_system,
        )
        if not append_ok:
            notify.operation_failed(
                ctx,
                reason="write_text_archive_failed",
                request=request,
                target=dest_path,
            )
            return None

        return dest_path, appended

    def _archive_file(
        self,
        ctx: Context,
        request: ArchiveRequest,
        *,
        src_path: str,
        body: str,
        timestamp: float | None,
        base_dir: str,
        allowed_root: str,
        operating_system: OperatingSystem,
    ) -> tuple[str, bool] | None:
        dest_dir = paths.resolve_dest_dir(
            ctx,
            request,
            src_path=src_path,
            base_dir=base_dir,
            allowed_root=allowed_root,
        )
        if not dest_dir:
            return None

        dest_path = storage.unique_file_archive_path(
            dest_dir=dest_dir,
            src_path=src_path,
            date_label=clock.archive_entry_date(timestamp).isoformat(),
        )
        if not dest_path:
            notify.operation_failed(
                ctx,
                reason="unique_archive_name_failed",
                request=request,
                target=dest_dir,
            )
            return None
        if paths.is_ignored_path(ctx, dest_path, role="dest"):
            return None
        if paths.rejects_config_path(ctx, dest_path):
            notify.security_block(
                ctx,
                reason="config_path_rejected",
                role="dest",
                flag=paths.dest_flag_for_request(request),
                request=request,
                target=dest_path,
            )
            return None
        if not storage.write_new_archive_file(
            dest_path,
            body,
            operating_system=operating_system,
        ):
            notify.operation_failed(
                ctx,
                reason="write_file_archive_failed",
                request=request,
                target=dest_path,
            )
            return None
        return dest_path, True

    def _archive_request(
        self,
        ctx: Context,
        request: ArchiveRequest,
        event: paths.ArchiveEvent,
        operating_system: OperatingSystem,
    ) -> dict[str, int] | None:
        base_dir = event.base_dir
        allowed_root = paths.source_allowed_root(ctx, request, event)
        if allowed_root is None:
            return None

        src_path = paths.resolve_source_path(
            ctx,
            request,
            base_dir=base_dir,
            allowed_root=allowed_root,
        )
        if not src_path:
            return None

        stamp = self._activity.eligible_source(ctx, src_path, request)
        if stamp is None:
            return None

        source_content = self._read_source_content(
            ctx,
            request,
            src_path,
            operating_system,
        )
        if source_content is None:
            return None
        body, retained_source = source_content

        timestamp = clock.archive_entry_timestamp(ctx, src_path)
        # An editor can replace the source while Git is checking its age.
        try:
            if storage.file_stamp(os.lstat(src_path)) != stamp:
                notify.skip(ctx, "source_changed", target=src_path)
                return None
        except OSError:
            notify.skip(ctx, "source_unavailable", target=src_path)
            return None
        write_archive = (
            self._archive_text
            if request.output_mode is ArchiveOutputMode.TEXT
            else self._archive_file
        )
        result = write_archive(
            ctx,
            request,
            src_path=src_path,
            body=body,
            timestamp=timestamp,
            base_dir=base_dir,
            allowed_root=allowed_root,
            operating_system=operating_system,
        )
        if result is None:
            return None
        dest_path, written = result
        if not storage.write_text_no_follow(
            src_path,
            retained_source,
            operating_system=operating_system,
            expected=stamp,
        ):
            notify.operation_failed(
                ctx,
                reason="rewrite_source_failed",
                request=request,
                target=src_path,
            )
            return None
        logger.info(
            log_record(
                "archive.done",
                id=ctx.event_id,
                event=ctx.event.event_type if ctx.event else None,
                path=ctx.path,
                flag=request.flag,
                line=request.line,
                src=src_path,
                dest=dest_path,
                written=written,
            )
        )
        return {src_path: 1, dest_path: 1} if written else {src_path: 1}

    @staticmethod
    def _merge_changes(
        items: list[dict[str, int] | None],
    ) -> dict[str, int] | None:
        merged: dict[str, int] = {}
        for item in items:
            if not item:
                continue
            for path_value, times in item.items():
                merged[path_value] = merged.get(path_value, 0) + times
        return merged or None

    def _archive_requests_if_needed(
        self,
        ctx: Context,
        operating_system: OperatingSystem,
    ) -> dict[str, int] | None:
        event = paths.archive_event(ctx)
        if event is None:
            return None
        return self._merge_changes(
            [
                self._archive_request(ctx, request, event, operating_system)
                for request in requests.requests_for_context(ctx)
            ]
        )

    def opened(self, ctx: Context, system: System) -> ModuleResult | None:
        changed = self._archive_requests_if_needed(ctx, system.operating_system)
        return ModuleResult(context=ctx, changed=changed) if changed else None

    def modified(self, ctx: Context, system: System) -> ModuleResult | None:
        changed = self._archive_requests_if_needed(ctx, system.operating_system)
        return ModuleResult(context=ctx, changed=changed) if changed else None

    def created(self, ctx: Context, system: System) -> ModuleResult | None:
        changed = self._archive_requests_if_needed(ctx, system.operating_system)
        return ModuleResult(context=ctx, changed=changed) if changed else None

    def moved(self, ctx: Context, system: System) -> ModuleResult | None:
        changed = self._archive_requests_if_needed(ctx, system.operating_system)
        return ModuleResult(context=ctx, changed=changed) if changed else None
