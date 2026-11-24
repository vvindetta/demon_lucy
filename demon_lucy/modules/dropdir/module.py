from __future__ import annotations

import os
import time
from dataclasses import replace

from demon_lucy.lib.args.models import KnownArg, Template
from demon_lucy.lib.path import canonical_path
from demon_lucy.modules.abstract_module import (
    AbstractModule,
    Context,
    ModuleResult,
    System,
)
from demon_lucy.modules.dropdir.actions import (
    action_context,
    action_delay_seconds,
    action_rules,
    init_action_rules,
    matches_selector,
    merge_changes,
    move_back_to_source,
    run_action_modules,
)

DROPDIR_TEMPLATE: Template = [
    KnownArg(
        name="dropdir-init",
        value_type=str,
        default=[],
        literal_value_count=1,
        description="In a folder's init.md, apply temporary Lucy flags to files dropped directly into that folder. Repeat for more actions; files return to their source before actions run. Usage: --dropdir-init \"<flags>\". Example: --dropdir-init \"--linker-root\".",
    ),
    KnownArg(
        name="dropdir-action",
        value_type=str,
        default=[],
        literal_value_count=2,
        description="Apply temporary Lucy flags when a file is dropped into a matching directory. Repeat the flag for additional rules. Usage: --dropdir-action \"<flags>\" <directory>. Example: --dropdir-action \"--linker-root\" \"/notes/directory\".",
    ),
    KnownArg(
        name="dropdir-action-delay-milliseconds",
        value_type=int,
        default=0,
        description="Delay in milliseconds between returning the dropped file and running its actions.",
    ),
]


class DropDir(AbstractModule):
    name: str = "dropdir"
    # Return dropped files before other modules can block or change their path.
    priority: int = -1
    template = DROPDIR_TEMPLATE

    def moved(self, ctx: Context, system: System) -> ModuleResult | None:
        event = ctx.event
        if (
            event is None
            or event.is_directory
            or not event.src_path
            or not event.dest_path
        ):
            return None
        src_dir = os.path.dirname(os.fsdecode(event.src_path))
        dest_dir = os.path.dirname(os.fsdecode(event.dest_path))
        if canonical_path(src_dir) == canonical_path(dest_dir):
            return None

        actions = [*action_rules(ctx), *init_action_rules(ctx, system)]
        if not actions:
            return None

        file_path = canonical_path(ctx.path)
        matched_actions = [
            action
            for action in actions
            if matches_selector(file_path=file_path, raw_selector=action.selector)
        ]
        if not matched_actions:
            return None

        action_path, move_back_changed = move_back_to_source(
            ctx=ctx,
            destination_path=file_path,
        )

        delay_seconds = action_delay_seconds(ctx)
        if delay_seconds > 0:
            time.sleep(delay_seconds)

        current_path = action_path
        changed = move_back_changed
        for action in matched_actions:
            next_ctx = action_context(
                path=current_path,
                base_ctx=ctx,
                action=action,
                system=system,
            )
            if next_ctx is None:
                continue
            action_result = run_action_modules(
                source_module=self,
                ctx=next_ctx,
                system=system,
            )
            if action_result is None:
                continue
            changed = merge_changes(changed, action_result.changed)
            current_path = action_result.context.path

        if not changed and current_path == ctx.path:
            return None
        return ModuleResult(
            context=replace(ctx, path=current_path),
            changed=changed,
        )
