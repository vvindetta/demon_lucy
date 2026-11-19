from __future__ import annotations

import json
import os
import signal
import subprocess
from pathlib import Path

import pytest

from demon_lucy.lib import agent_cli
from demon_lucy.lib.agent_cli import AgentProvider, AgentRunError, run_web_agent


@pytest.fixture
def cli(monkeypatch):
    captured = {}
    response = {
        "found": True,
        "answer": "Released.",
        "sources": ["https://example.com/news"],
    }

    class Process:
        returncode = 0
        pid = 123456
        stdout = ""
        stderr = ""

        def __init__(self, command, **kwargs):
            captured.update(command=command, kwargs=kwargs)
            if "--output-schema" in command:
                captured["schema"] = json.loads(
                    Path(command[command.index("--output-schema") + 1]).read_text()
                )
                Path(command[command.index("--output-last-message") + 1]).write_text(
                    json.dumps(response)
                )
            else:
                captured["schema"] = json.loads(
                    command[command.index("--json-schema") + 1]
                )
                self.stdout = json.dumps(
                    {
                        "subtype": "success",
                        "is_error": False,
                        "structured_output": response,
                    }
                )

        def communicate(self, input=None, timeout=None):
            captured.update(input=input, timeout=timeout)
            return self.stdout, self.stderr

    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(agent_cli.subprocess, "Popen", Process)
    if os.name == "posix":
        monkeypatch.setattr(agent_cli.os, "killpg", lambda pid, sig: None)
    return captured, response, Process


def _run(provider=AgentProvider.CODEX, model=""):
    return run_web_agent(
        provider=provider,
        model=model,
        instructions="Search the web.",
        task={"question": "Вышел сезон?", "today": "2026-11-08"},
        schema={"type": "object"},
        timeout_seconds=17,
    )


@pytest.mark.parametrize("provider", list(AgentProvider))
@pytest.mark.parametrize("model", ["", "chosen-model"])
def test_agent_input_output_and_isolated_workdir(cli, provider, model):
    captured, response, _ = cli
    assert _run(provider, model) == response
    command = captured["command"]
    assert command[0] == f"/bin/{provider.value}"
    assert captured["schema"] == {"type": "object"}
    assert json.loads(captured["input"]) == {
        "question": "Вышел сезон?",
        "today": "2026-11-08",
    }
    assert captured["timeout"] == 17
    assert captured["kwargs"]["shell"] is False
    assert captured["kwargs"]["start_new_session"] is (os.name == "posix")
    assert not Path(captured["kwargs"]["cwd"]).exists()
    if model:
        assert command[command.index("--model") + 1] == model
    else:
        assert "--model" not in command


def test_codex_enables_live_search_without_inherited_tools(cli):
    _run()
    command = cli[0]["command"]
    for option in (
        "--ignore-user-config",
        "--ignore-rules",
        "--ephemeral",
        "--skip-git-repo-check",
        "--strict-config",
    ):
        assert option in command
    assert command[command.index("--ask-for-approval") + 1] == "never"
    assert command[-1] == "-"
    assert 'web_search="live"' in command
    assert 'permissions.lucy_research.filesystem={":minimal"="read"}' in command
    for feature in (
        "shell_tool",
        "unified_exec",
        "hooks",
        "plugins",
        "apps",
        "remote_plugin",
        "multi_agent",
        "memories",
        "goals",
        "view_image",
        "computer_use",
    ):
        assert f"features.{feature}=false" in command
    assert "project_doc_max_bytes=0" in command
    assert "features.skip_host_skill_discovery=true" in command


def test_claude_only_exposes_web_tools_and_preserves_login(cli):
    _run(AgentProvider.CLAUDE)
    command = cli[0]["command"]
    for option in ("--tools", "--allowedTools"):
        assert command[command.index(option) + 1] == "WebSearch,WebFetch"
    assert command[command.index("--permission-mode") + 1] == "dontAsk"
    assert command[command.index("--setting-sources") + 1] == ""
    assert json.loads(command[command.index("--settings") + 1])["disableAllHooks"]
    assert json.loads(command[command.index("--mcp-config") + 1]) == {"mcpServers": {}}
    for option in (
        "--strict-mcp-config",
        "--no-session-persistence",
        "--disable-slash-commands",
        "--no-chrome",
    ):
        assert option in command
    assert "--bare" not in command
    assert "--dangerously-skip-permissions" not in command


@pytest.mark.parametrize("provider", list(AgentProvider))
def test_agent_nonzero_exit(cli, provider):
    cli[2].returncode = 1
    cli[2].stderr = "Login required"
    with pytest.raises(AgentRunError, match="Login required") as error:
        _run(provider)
    assert error.value.reason == "agent_failed"


def test_claude_auth_failure_uses_message_without_json_envelope(cli, monkeypatch):
    cli[2].returncode = 1
    payload = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "result": "Not logged in",
            "session_id": "private-metadata",
        }
    )
    monkeypatch.setattr(cli[2], "communicate", lambda *args, **kwargs: (payload, ""))
    with pytest.raises(AgentRunError) as error:
        _run(AgentProvider.CLAUDE)
    assert str(error.value) == "Not logged in"


@pytest.mark.parametrize("provider", list(AgentProvider))
def test_missing_executable(monkeypatch, provider):
    monkeypatch.setattr(agent_cli.shutil, "which", lambda name: None)
    with pytest.raises(AgentRunError) as error:
        _run(provider)
    assert error.value.reason == "executable_not_found"


def test_start_failure(cli, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("Cannot start agent")

    monkeypatch.setattr(agent_cli.subprocess, "Popen", fail)
    with pytest.raises(AgentRunError) as error:
        _run()
    assert error.value.reason == "process_start_failed"


@pytest.mark.parametrize("provider", list(AgentProvider))
def test_timeout_reaps_process_group(cli, monkeypatch, provider):
    calls = []

    def communicate(self, input=None, timeout=None):
        calls.append(timeout)
        if timeout:
            raise subprocess.TimeoutExpired("agent", timeout)
        return "", ""

    monkeypatch.setattr(cli[2], "communicate", communicate)
    killed = []
    if os.name == "posix":
        monkeypatch.setattr(
            agent_cli.os, "killpg", lambda pid, sig: killed.append((pid, sig))
        )
    else:
        monkeypatch.setattr(
            cli[2], "kill", lambda self: killed.append(True), raising=False
        )
    with pytest.raises(AgentRunError) as error:
        _run(provider)
    assert error.value.reason == "timeout"
    assert calls == [17, None]
    assert killed == ([(123456, signal.SIGKILL)] if os.name == "posix" else [True])


@pytest.mark.parametrize(
    "payload,reason",
    [
        ("not json", "invalid_response"),
        ("[]", "invalid_response"),
        ('{"subtype":"success","result":"unstructured"}', "invalid_response"),
        (
            '{"subtype":"error_max_turns","is_error":true,"errors":["limit"]}',
            "agent_failed",
        ),
        (
            '{"subtype":"success","is_error":true,"structured_output":{}}',
            "agent_failed",
        ),
    ],
)
def test_claude_invalid_or_failed_response(cli, monkeypatch, payload, reason):
    monkeypatch.setattr(cli[2], "communicate", lambda *args, **kwargs: (payload, ""))
    with pytest.raises(AgentRunError) as error:
        _run(AgentProvider.CLAUDE)
    assert error.value.reason == reason


@pytest.mark.parametrize("payload", [None, "not json", ""])
def test_codex_missing_or_invalid_output(cli, monkeypatch, payload):
    def communicate(self, input=None, timeout=None):
        output = Path(cli[0]["kwargs"]["cwd"]) / "result.json"
        if payload is None:
            output.unlink()
        else:
            output.write_text(payload)
        return "", ""

    monkeypatch.setattr(cli[2], "communicate", communicate)
    with pytest.raises(AgentRunError) as error:
        _run()
    assert error.value.reason == "invalid_response"
