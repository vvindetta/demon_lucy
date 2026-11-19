"""Structured web research through an installed, authenticated agent CLI."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Any


class AgentProvider(StrEnum):
    CODEX = "codex"
    CLAUDE = "claude"


class AgentRunError(RuntimeError):
    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        super().__init__(detail)


def _codex_command(
    executable: str, workdir: Path, instructions: str, schema: dict[str, Any]
) -> list[str]:
    schema_path = workdir / "schema.json"
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    command = [
        executable,
        "--ask-for-approval",
        "never",
        "exec",
        "--strict-config",
        "--ignore-user-config",
        "--ignore-rules",
        "--ephemeral",
        "--skip-git-repo-check",
        "--color",
        "never",
        "--cd",
        str(workdir),
        "--output-schema",
        str(schema_path),
        "--output-last-message",
        str(workdir / "result.json"),
    ]
    settings = [
        'default_permissions="lucy_research"',
        'permissions.lucy_research.filesystem={":minimal"="read"}',
        f"developer_instructions={json.dumps(instructions, ensure_ascii=False)}",
        'web_search="live"',
        'shell_environment_policy.inherit="none"',
        'history.persistence="none"',
        "project_doc_max_bytes=0",
        "project_root_markers=[]",
        'file_opener="none"',
        "feedback.enabled=false",
        "features.skip_host_skill_discovery=true",
    ]
    # Keep login credentials, but do not inherit project instructions, tools,
    # plugins, hooks, or the user's agent configuration.
    settings.extend(
        f"features.{feature}=false"
        for feature in (
            "apps",
            "remote_plugin",
            "plugins",
            "multi_agent",
            "hooks",
            "memories",
            "goals",
            "shell_tool",
            "unified_exec",
            "shell_snapshot",
            "skill_mcp_dependency_install",
            "skill_search",
            "view_image",
            "browser_use",
            "computer_use",
            "image_generation",
            "code_mode",
        )
    )
    for setting in settings:
        command.extend(["--config", setting])
    return command


def _claude_command(
    executable: str, instructions: str, schema: dict[str, Any]
) -> list[str]:
    return [
        executable,
        "--print",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(schema),
        "--system-prompt",
        instructions,
        "--tools",
        "WebSearch,WebFetch",
        "--allowedTools",
        "WebSearch,WebFetch",
        "--permission-mode",
        "dontAsk",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--setting-sources",
        "",
        "--settings",
        '{"disableAllHooks":true,"autoMemoryEnabled":false}',
        "--disable-slash-commands",
        "--no-chrome",
        "--no-session-persistence",
    ]


def _stop_process(process: subprocess.Popen[str]) -> None:
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        process.kill()
    process.communicate()


def run_web_agent(
    *,
    provider: AgentProvider,
    model: str,
    instructions: str,
    task: dict[str, Any],
    schema: dict[str, Any],
    timeout_seconds: int,
) -> Any:
    """Return structured JSON; the agent never receives a source file path.

    Authentication uses the CLI's normal login. Only web research is enabled;
    callers validate the response and apply any local changes themselves.
    """
    if timeout_seconds <= 0:
        raise AgentRunError(
            "invalid_timeout", "Agent timeout must be greater than zero"
        )
    executable = shutil.which(provider.value)
    if executable is None:
        raise AgentRunError(
            "executable_not_found", f"{provider.value} was not found in PATH"
        )

    with tempfile.TemporaryDirectory(prefix="lucy-research-") as directory:
        workdir = Path(directory)
        if provider is AgentProvider.CODEX:
            command = _codex_command(executable, workdir, instructions, schema)
        elif provider is AgentProvider.CLAUDE:
            command = _claude_command(executable, instructions, schema)
        else:
            raise AgentRunError("invalid_provider", f"Unsupported provider: {provider}")
        if model:
            command.extend(["--model", model])
        if provider is AgentProvider.CODEX:
            command.append("-")

        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=directory,
                text=True,
                encoding="utf-8",
                shell=False,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            raise AgentRunError("process_start_failed", str(exc)) from exc
        try:
            stdout, stderr = process.communicate(
                json.dumps(task, ensure_ascii=False), timeout=timeout_seconds
            )
        except subprocess.TimeoutExpired as exc:
            _stop_process(process)
            raise AgentRunError(
                "timeout", f"{provider.value} exceeded {timeout_seconds} seconds"
            ) from exc
        except BaseException:
            _stop_process(process)
            raise

        if process.returncode != 0:
            detail = (stderr or stdout).strip()
            if provider is AgentProvider.CLAUDE:
                try:
                    failure = json.loads(stdout)
                    if isinstance(failure, dict):
                        detail = str(
                            failure.get("errors") or failure.get("result") or detail
                        )
                except ValueError:
                    pass
            raise AgentRunError(
                "agent_failed",
                detail[-1000:]
                or f"{provider.value} exited with code {process.returncode}",
            )
        try:
            if provider is AgentProvider.CODEX:
                return json.loads((workdir / "result.json").read_text(encoding="utf-8"))
            envelope = json.loads(stdout)
            if not isinstance(envelope, dict):
                raise ValueError("Claude response is not an object")
            if envelope.get("is_error") or envelope.get("subtype") != "success":
                raise AgentRunError(
                    "agent_failed",
                    str(
                        envelope.get("errors")
                        or envelope.get("result")
                        or envelope.get("subtype")
                    )[-1000:],
                )
            if "structured_output" not in envelope:
                raise ValueError("Claude returned no structured output")
            return envelope["structured_output"]
        except (OSError, ValueError) as exc:
            raise AgentRunError("invalid_response", str(exc)) from exc
