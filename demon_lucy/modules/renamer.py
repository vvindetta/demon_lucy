import codecs
import logging
import os
import re
import stat
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from demon_lucy.lib.args.models import KnownArg, Template
from demon_lucy.lib.file_open import open_file_no_follow
from demon_lucy.lib.logfmt import log_record
from demon_lucy.lib.notifications import safe_notify
from demon_lucy.lib.operating_system import detect_operating_system
from demon_lucy.lib.path import path_is_inside, sibling_file_path
from demon_lucy.modules.abstract_module import (
    AbstractModule,
    Context,
    ModuleResult,
    System,
)

logger = logging.getLogger(__name__)

# Tabs and line endings are normal in notes. Reject other control characters.
_BINARY_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _regular_file_info(path: str) -> os.stat_result | None:
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return None
    return info


def _note_encoding(prefix: bytes) -> str:
    # The UTF-32 LE marker starts with the UTF-16 LE marker.
    if prefix.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return "utf-32"
    if prefix.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    return "utf-8"


def _auto_rename_skip_reason(path: str, info: os.stat_result) -> str | None:
    """Check a new note once, without waiting for the writer or following links."""
    if not info.st_size:
        return None
    try:
        fd = open_file_no_follow(
            path,
            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0),
            operating_system=detect_operating_system(),
        )
        try:
            before = os.fstat(fd)
            if not os.path.samestat(info, before):
                return "file_changed"
            # Limit the scan to the initial size even if a writer keeps appending.
            remaining = before.st_size
            decoder = None
            while remaining:
                chunk = os.read(fd, min(remaining, 64 * 1024))
                if not chunk:
                    return "file_changed"
                if decoder is None:
                    decoder = codecs.getincrementaldecoder(_note_encoding(chunk))()
                remaining -= len(chunk)
                if _BINARY_CONTROLS.search(decoder.decode(chunk, final=not remaining)):
                    return "binary_content"
        finally:
            os.close(fd)
        after = os.lstat(path)
        if (
            not os.path.samestat(before, after)
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            return "file_changed"
    except UnicodeDecodeError:
        return "invalid_encoding"
    except OSError:
        return "unreadable"
    return None


class Renamer(AbstractModule):
    name: str = "renamer"
    priority: int = 20

    template: Template = [
        KnownArg(
            name="rename",
            value_type=str,
            default=None,
            description="Rename the current note in the same folder. Usage: --rename <filename>. Example: --rename daily.md.",
        ),
        KnownArg(
            name="rename-auto",
            value_type=bool,
            default=False,  # IMPORTANT: for your argparse bool handling, default is a bool, not [False]
            description="On creation, add an extension to extensionless notes and name one-letter scratch files using --rename-auto-format. Accept empty files, UTF-8, and UTF-16 or UTF-32 with a BOM.",
        ),
        KnownArg(
            name="rename-auto-format",
            value_type=str,
            default="md",
            description="Extension used for automatic note names. Examples: --rename-auto-format md; --rename-auto-format txt.",
        ),
        KnownArg(
            name="rename-auto-exclude-names",
            value_type=str,
            default=["fp-lib-table", "sym-lib-table"],
            startup_only=True,
            description="Skip exact filenames during automatic renaming. Set this list in the config or CLI. Use the flag alone to clear it.",
        ),
    ]

    def _is_auto_source_name(self, path: str) -> bool:
        base = os.path.basename(path)
        stem, _ext = os.path.splitext(base)
        name = (stem or base).strip()
        return len(name) == 1 and name.isalpha()

    def _auto_extension(self, value: str) -> Optional[str]:
        raw_extension = value.strip().lstrip(".")
        if not raw_extension:
            return None
        if "%" in raw_extension:
            return None
        if os.path.basename(raw_extension) != raw_extension:
            return None
        if "\\" in raw_extension:
            return None
        if raw_extension in (".", ".."):
            return None

        return raw_extension

    def _render_auto_name(self, *, extension: str, now: datetime) -> Optional[str]:
        extension = self._auto_extension(extension)
        if extension is None:
            return None
        return f"{now.strftime('%d-%m')}.{extension}"

    def _render_missing_extension_name(
        self,
        *,
        path: str,
        extension: str,
    ) -> str | None:
        extension = self._auto_extension(extension)
        if extension is None:
            return None
        return f"{os.path.basename(path)}.{extension}"

    def _with_collision_suffix(self, *, name: str, suffix: str) -> str:
        stem, ext = os.path.splitext(name)
        return f"{stem}-{suffix}{ext}"

    def _auto_name_candidates(self, *, base_name: str, now: datetime) -> Iterator[str]:
        yield base_name
        yield self._with_collision_suffix(name=base_name, suffix=now.strftime("%H%M"))
        yield self._with_collision_suffix(name=base_name, suffix=now.strftime("%H%M%S"))
        yield self._with_collision_suffix(
            name=base_name,
            suffix=now.strftime("%H%M%S-%f"),
        )

        second_prefix = now.strftime("%H%M%S")
        for counter in range(1, 10000):
            yield self._with_collision_suffix(
                name=base_name,
                suffix=f"{second_prefix}-{counter:03d}",
            )

    def _apply_manual(
        self,
        *,
        path: str,
        new_name: str | None,
    ) -> tuple[str, dict[str, int]] | None:
        if new_name is None:
            return None

        old_path = path
        if _regular_file_info(old_path) is None:
            return None

        new_path = str(sibling_file_path(old_path, new_name.strip()))

        if old_path == new_path:
            return None
        if os.path.lexists(new_path):
            return None

        try:
            os.rename(old_path, new_path)
            return new_path, {old_path: 1, new_path: 1}
        except OSError:
            return None

    def _apply_auto_on_create(
        self,
        *,
        path: str,
        enabled: bool,
        extension: str,
        event_id: str | None = None,
    ) -> tuple[str, dict[str, int]] | None:
        if not enabled:
            return None

        old_path = path
        info = _regular_file_info(old_path)
        if info is None:
            return None

        now = datetime.now()
        if not Path(old_path).suffix:
            new_name = self._render_missing_extension_name(
                path=old_path,
                extension=extension,
            )
        elif self._is_auto_source_name(old_path):
            new_name = self._render_auto_name(extension=extension, now=now)
        else:
            return None

        if not new_name:
            return None

        reason = _auto_rename_skip_reason(old_path, info)
        if reason:
            logger.info(
                log_record(
                    "renamer.skip",
                    id=event_id,
                    reason=reason,
                    path=old_path,
                    event="created",
                )
            )
            return None

        dir_path = os.path.dirname(old_path)
        for candidate in self._auto_name_candidates(base_name=new_name, now=now):
            new_path = os.path.abspath(os.path.join(dir_path, candidate))
            if old_path == new_path:
                return None
            if os.path.lexists(new_path):
                continue

            try:
                os.rename(old_path, new_path)
                return new_path, {old_path: 1, new_path: 1}
            except FileExistsError:
                continue
            except OSError:
                return None
        return None

    def _apply(self, ctx: Context, *, on_create: bool = False) -> ModuleResult | None:
        new_name = ctx.args.require("rename").value
        auto = on_create and ctx.args.require("rename-auto").value
        if new_name is None and not auto:
            return None

        # The manager resolves symlinks in ctx.path. Watchdog still carries
        # the original directory entry, including the destination of a save.
        event = ctx.event
        original = ctx.path
        if event is not None:
            original = os.fsdecode(
                event.dest_path if event.event_type == "moved" else event.src_path
            )
        roots = ctx.args.require("sys-watch-paths").value
        reason = None
        if os.path.islink(original):
            reason = "symlink"
        elif roots and not any(
            path_is_inside(ctx.path, root) for root in roots if root
        ):
            reason = "outside_watch_roots"
        if reason:
            logger.info(
                log_record(
                    "renamer.skip",
                    id=ctx.event_id,
                    reason=reason,
                    src=original,
                    path=ctx.path,
                    event=event.event_type if event else None,
                )
            )
            return None

        try:
            renamed = self._apply_manual(path=ctx.path, new_name=new_name)
        except ValueError as exc:
            logger.error(
                log_record(
                    "renamer.invalid_name", id=ctx.event_id, path=ctx.path, error=exc
                )
            )
            safe_notify(
                f"rename:{ctx.path}",
                f"Could not rename {ctx.path}: {exc}",
                args=ctx.args,
            )
            return None
        if auto and renamed is None:
            if (
                os.path.basename(ctx.path)
                in ctx.args.require("rename-auto-exclude-names").value
            ):
                logger.info(
                    log_record(
                        "renamer.skip",
                        id=ctx.event_id,
                        reason="excluded_name",
                        path=ctx.path,
                        event="created",
                    )
                )
                return None
            renamed = self._apply_auto_on_create(
                path=ctx.path,
                enabled=auto,
                extension=ctx.args.require("rename-auto-format").value,
                event_id=ctx.event_id,
            )
        if renamed is None:
            return None
        new_path, changed = renamed
        return ModuleResult(
            context=replace(ctx, path=new_path),
            changed=changed,
        )

    def created(self, ctx: Context, system: System) -> ModuleResult | None:
        return self._apply(ctx, on_create=True)

    def modified(self, ctx: Context, system: System) -> ModuleResult | None:
        return self._apply(ctx)

    def moved(self, ctx: Context, system: System) -> ModuleResult | None:
        return self._apply(ctx)
