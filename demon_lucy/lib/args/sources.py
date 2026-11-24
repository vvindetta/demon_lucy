import logging
import sys
from dataclasses import replace

from demon_lucy.lib.args.models import (
    ArgSource,
    KnownArg,
    ParsedArgs,
    Template,
    UnknownArg,
)
from demon_lucy.lib.args.parser import (
    is_valid_flag_token,
    parse_args,
    split_arg_line,
)
from demon_lucy.lib.command_blocks import command_block_aliases, find_command_blocks
from demon_lucy.lib.logfmt import log_record

logger = logging.getLogger(__name__)


def _parse_config_args(
    path: str, template: Template, *, deferred_template: Template | None = None
) -> ParsedArgs:
    parsed = parse_args(
        template=template,
        args=[],
    )

    with open(path, "r", encoding="utf-8") as file:
        for lineno, line in enumerate(file, start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                line_args = split_arg_line(line)
            except ValueError as exc:
                logger.warning(
                    log_record(
                        "args.config_line_invalid",
                        path=path,
                        line=lineno,
                        error=exc,
                    )
                )
                continue
            parsed = parsed.merged_with(
                parse_args(
                    template=template,
                    args=line_args,
                    source=ArgSource.CONFIG,
                    include_defaults=False,
                    line=lineno,
                    deferred_template=deferred_template,
                ),
                accumulate=True,
            )
    return parsed


def parse_note_args(
    path: str,
    template: Template,
    *,
    deferred_template: Template | None = None,
    command_alias_rules: list[str] | None = None,
) -> ParsedArgs:
    try:
        with open(path, "r", encoding="utf-8") as file:
            lines = file.readlines()
    except FileNotFoundError:
        logger.info(log_record("args.file_missing", path=path))
        return ParsedArgs()
    except (UnicodeDecodeError, OSError) as exc:
        logger.info(log_record("args.file_unreadable", path=path, error=exc))
        return ParsedArgs()

    merged_known: dict[str, KnownArg] = {}
    merged_unknown: list[UnknownArg] = []

    block_lines: set[int] = set()
    block_headers: set[int] = set()
    if any(argument.name == "new" for argument in template):
        aliases = command_block_aliases(
            lines,
            opening_flag="--new",
            template=template,
            configured_rules=command_alias_rules or (),
        )
        blocks = find_command_blocks(lines, opening_flag="--new", aliases=aliases)
        block_headers = {block.start + 1 for block in blocks}
        block_lines = {
            number
            for block in blocks
            for number in range(block.start + 2, block.end + 1)
        }

    for lineno, raw_line in enumerate(lines, start=1):
        if lineno in block_lines:
            continue
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        try:
            tokens = split_arg_line(stripped)
        except ValueError as exc:
            logger.info(
                log_record(
                    "args.file_line_invalid",
                    path=path,
                    line=lineno,
                    error=exc,
                )
            )
            continue

        if not tokens or not is_valid_flag_token(tokens[0]):
            continue

        line_parsed = parse_args(
            template=template,
            args=tokens,
            source=ArgSource.FILE,
            include_defaults=False,
            line=lineno,
            deferred_template=deferred_template,
        )

        if lineno in block_headers:
            # A malformed block header is still one command, not permission to
            # execute trailing flags against the source file.
            line_parsed = ParsedArgs(
                known=tuple(arg for arg in line_parsed.known if arg.name == "new"),
                unknown=line_parsed.unknown,
            )

        merged_unknown.extend(line_parsed.unknown)

        for argument in line_parsed.known:
            if argument.startup_only:
                logger.info(
                    log_record(
                        "args.file_flag_ignored",
                        path=path,
                        line=lineno,
                        flag=f"--{argument.name}",
                        reason="startup_only",
                    )
                )
                continue
            existing = merged_known.get(argument.name)
            if (
                existing is not None
                and isinstance(argument.value, list)
                and (argument.value or argument.literal_first_value)
            ):
                merged_known[argument.name] = replace(
                    argument,
                    value=[*existing.value, *argument.value],
                    lines=(*existing.lines, *argument.lines),
                    flag_lines=(*existing.flag_lines, *argument.flag_lines),
                )
            elif existing is not None and argument.value_type is bool:
                merged_known[argument.name] = replace(
                    argument,
                    lines=(*existing.lines, *argument.lines),
                    flag_lines=(*existing.flag_lines, *argument.flag_lines),
                )
            else:
                merged_known[argument.name] = argument

    return ParsedArgs(
        known=tuple(merged_known.values()),
        unknown=tuple(merged_unknown),
    )


def load_args(
    template: Template, *, deferred_template: Template | None = None
) -> ParsedArgs:
    startup_args = parse_args(
        template=template,
        args=sys.argv[1:],
        deferred_template=deferred_template,
    )
    config_path_arg = startup_args.find("sys-config-path")
    if config_path_arg is None:
        return startup_args

    try:
        config_args = _parse_config_args(
            path=config_path_arg.value,
            template=template,
            deferred_template=deferred_template,
        )
    except FileNotFoundError:
        logger.warning(
            log_record(
                "args.config_missing",
                path=config_path_arg.value,
                fallback="startup_args",
            )
        )
        return startup_args

    return config_args.merged_with(
        ParsedArgs(
            known=startup_args.known_from(ArgSource.CLI),
            unknown=startup_args.unknown,
        ),
    )
