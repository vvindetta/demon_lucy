from __future__ import annotations

import logging
import os
from pathlib import Path

from demon_lucy.lib.agent_cli import AgentProvider, AgentRunError
from demon_lucy.lib.args.models import KnownArg, Template
from demon_lucy.lib.logfmt import log_record
from demon_lucy.lib.notifications import safe_notify
from demon_lucy.lib.path import canonical_path
from demon_lucy.lib.text_file import SourceChangedError, write_text_atomic
from demon_lucy.modules.abstract_module import (
    AbstractModule,
    Context,
    ModuleResult,
    System,
)
from demon_lucy.modules.ask.questions import insert_answer, pending_questions
from demon_lucy.modules.ask.research import check_question

logger = logging.getLogger(__name__)


class Ask(AbstractModule):
    name = "ask"
    template: Template = [
        KnownArg(
            name="ask",
            value_type=str,
            default="",
            description="CLI only: check pending '- question' lines in this file once; mark confirmed items '+' and add a short answer below.",
        ),
        KnownArg(
            name="ask-provider",
            value_type=AgentProvider,
            default=AgentProvider.CODEX,
            description="Local web research CLI: codex or claude. Requires an existing login.",
        ),
        KnownArg(
            name="ask-model",
            value_type=str,
            default="",
            description="Research model; empty uses the selected CLI's default model.",
        ),
        KnownArg(
            name="ask-timeout-seconds",
            value_type=int,
            default=900,
            description="Timeout in seconds for each question.",
        ),
    ]

    def cli(self, ctx: Context, system: System) -> ModuleResult | None:
        config = {argument.name: argument.value for argument in ctx.args.known}
        path = canonical_path(os.path.join(ctx.path, os.path.expanduser(config["ask"])))
        provider = config["ask-provider"]
        answered = 0
        try:
            if not config["ask"]:
                raise AgentRunError("missing_path", "Use --ask <file>")
            if config["ask-timeout-seconds"] <= 0:
                raise AgentRunError(
                    "invalid_timeout", "--ask-timeout-seconds must be greater than zero"
                )
            if not Path(path).is_file():
                raise AgentRunError(
                    "invalid_path", "--ask requires an existing regular text file"
                )
            snapshot = Path(path).read_bytes().decode("utf-8")
            questions = pending_questions(snapshot)
            for question in questions:
                line = question.line + answered
                logger.info(
                    log_record(
                        "ask.check",
                        id=ctx.event_id,
                        path=path,
                        provider=provider,
                        line=line + 1,
                    )
                )
                result = check_question(
                    question.text,
                    provider=provider,
                    model=config["ask-model"],
                    timeout_seconds=config["ask-timeout-seconds"],
                )
                # Stop even after a pending result if the user edited the file.
                if Path(path).read_bytes() != snapshot.encode("utf-8"):
                    raise SourceChangedError(f"Source changed: {path}")
                if not result.found:
                    logger.info(
                        log_record(
                            "ask.pending",
                            id=ctx.event_id,
                            path=path,
                            line=line + 1,
                        )
                    )
                    continue
                updated = insert_answer(snapshot, line, result.answer)
                write_text_atomic(path, updated, expected_text=snapshot)
                snapshot = updated
                answered += 1
                logger.info(
                    log_record(
                        "ask.answered",
                        id=ctx.event_id,
                        path=path,
                        line=line + 1,
                    )
                )
        except (AgentRunError, OSError, UnicodeError) as exc:
            reason = (
                exc.reason
                if isinstance(exc, AgentRunError)
                else (
                    "source_changed"
                    if isinstance(exc, SourceChangedError)
                    else "file_error"
                )
            )
            logger.error(
                log_record(
                    "ask.run_failed",
                    id=ctx.event_id,
                    path=path,
                    provider=provider,
                    reason=reason,
                    answered=answered,
                    error=exc,
                )
            )
            safe_notify(
                f"ask:{path}",
                f"Ask could not finish {os.path.basename(path)}: {exc}",
                args=ctx.args,
                use_rare_mode=True,
            )
            raise ValueError(f"Ask failed ({reason}): {exc}") from exc

        logger.info(
            log_record(
                "ask.done",
                id=ctx.event_id,
                path=path,
                provider=provider,
                checked=len(questions),
                answered=answered,
            )
        )
        return ModuleResult(context=ctx, changed={path: answered} if answered else {})
