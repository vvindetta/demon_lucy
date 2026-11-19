from __future__ import annotations

from datetime import date
from pathlib import Path
import sys

import pytest

import main_oneshot
from demon_lucy.lib.agent_cli import AgentProvider, AgentRunError
from demon_lucy.lib.args.models import ArgSource
from demon_lucy.lib.args.parser import parse_args
from demon_lucy.modules.abstract_module import AbstractModule, System
from demon_lucy.modules.ask import Ask
from demon_lucy.modules.ask import module as ask_module
from demon_lucy.modules.ask import research
from demon_lucy.modules.ask.questions import pending_questions
from demon_lucy.modules.ask.research import ResearchResult, parse_result
from demon_lucy.runtime import DEMON_LUCY_STARTUP_TEMPLATE, MODULE_CLASSES
from tests.args_support import make_context

FOUND = ResearchResult(
    True, "Новый сезон вышел 8 ноября.", ("https://example.com/release",)
)
PENDING = ResearchResult(False, "", ())


@pytest.fixture
def notifications(monkeypatch):
    calls = []
    monkeypatch.setattr(
        ask_module, "safe_notify", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    return calls


@pytest.fixture
def keep_test_logging(monkeypatch):
    # Entrypoint logging setup must not remove pytest's capture handlers.
    monkeypatch.setattr(main_oneshot, "configure_logging", lambda args: None)
    monkeypatch.setattr(main_oneshot.logging, "basicConfig", lambda **kwargs: None)


def run(note: Path, **config):
    module = Ask()
    ctx = make_context(
        str(note.parent),
        module.template,
        {"ask": str(note), **config},
        run_mode="cli",
        source=ArgSource.CLI,
    )
    return module.cli(ctx, System(global_template=module.template, modules=[module]))


def test_ask_is_optional_and_only_handles_cli():
    defaults = parse_args(args=[], template=DEMON_LUCY_STARTUP_TEMPLATE)
    assert Ask in MODULE_CLASSES
    assert "ask" not in defaults.require("sys-modules").value
    for name in ("created", "modified", "moved", "deleted", "opened"):
        assert getattr(Ask, name) is getattr(AbstractModule, name)


def test_typed_settings():
    parsed = parse_args(
        args=[
            "--ask",
            "questions.md",
            "--ask-provider",
            "claude",
            "--ask-model",
            "sonnet",
            "--ask-timeout-seconds",
            "30",
        ],
        template=Ask.template,
    )
    assert parsed.unknown == ()
    assert parsed.require("ask").value == "questions.md"
    assert parsed.require("ask-provider").value is AgentProvider.CLAUDE
    assert parsed.require("ask-model").value == "sonnet"
    assert parsed.require("ask-timeout-seconds").value == 30
    defaults = parse_args(args=[], template=Ask.template)
    assert defaults.require("ask-provider").value is AgentProvider.CODEX
    assert defaults.require("ask-timeout-seconds").value == 900


def test_only_pending_top_level_plain_questions():
    text = """# Questions
- First?
+ Already answered
  Answer
- [ ] Task
- [x] Done
- [X] Done too
 - Indented list
    - Code
\t- Code too
> - Quoted list
````markdown
- Fenced
```
- Still fenced
````
~~~
- Another fence
~~~
--- include begin ---
- Generated
--- include end ---
-
-\x20\x20\x20\x20\x20
- - -
-\tПоследний вопрос?\x20\x20\x20
"""
    assert [q.text for q in pending_questions(text)] == ["First?", "Последний вопрос?"]


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("trailing", [True, False])
def test_success_preserves_text_newlines_mode_and_skips_completed(
    tmp_path, monkeypatch, newline, trailing
):
    note = tmp_path / "questions.md"
    text = newline.join(
        [
            "# Вопросы",
            "-  Сезон?  ",
            "  Existing context",
            "- Future?",
            "+ Old?",
            "  Old answer",
            "- Ещё?",
        ]
    )
    if trailing:
        text += newline
    note.write_bytes(text.encode())
    note.chmod(0o640)
    calls = []

    def check(question, **kwargs):
        calls.append((question, kwargs))
        return PENDING if question == "Future?" else FOUND

    monkeypatch.setattr(ask_module, "check_question", check)
    result = run(
        note,
        **{
            "ask-provider": AgentProvider.CLAUDE,
            "ask-model": "sonnet",
            "ask-timeout-seconds": 60,
        },
    )
    expected = text.replace(
        "-  Сезон?  ", "+  Сезон?  " + newline + "  " + FOUND.answer
    ).replace("- Ещё?", "+ Ещё?" + newline + "  " + FOUND.answer)
    assert note.read_bytes() == expected.encode()
    assert result.changed == {str(note): 2}
    assert note.stat().st_mode & 0o777 == 0o640
    assert [q for q, _ in calls] == ["Сезон?", "Future?", "Ещё?"]
    assert all(
        config
        == {"provider": AgentProvider.CLAUDE, "model": "sonnet", "timeout_seconds": 60}
        for _, config in calls
    )
    calls.clear()
    before = note.stat()
    assert run(note).changed == {}
    assert [q for q, _ in calls] == ["Future?"]
    assert note.stat().st_mtime_ns == before.st_mtime_ns
    assert "https://" not in note.read_text()


@pytest.mark.parametrize("text", ["- Future season?\n", "# No questions\n+ Done\n", ""])
def test_no_answers_means_no_write(tmp_path, monkeypatch, text):
    note = tmp_path / "questions.md"
    note.write_text(text)
    before = note.stat()
    monkeypatch.setattr(ask_module, "check_question", lambda *args, **kwargs: PENDING)
    assert run(note).changed == {}
    assert note.read_text() == text
    assert note.stat().st_mtime_ns == before.st_mtime_ns
    assert note.stat().st_ino == before.st_ino


def test_symlink_updates_target_without_replacing_link(tmp_path, monkeypatch):
    target = tmp_path / "target.md"
    target.write_text("- Season?\n")
    link = tmp_path / "link.md"
    link.symlink_to(target.name)
    monkeypatch.setattr(ask_module, "check_question", lambda *args, **kwargs: FOUND)
    assert run(link).changed == {str(target): 1}
    assert link.is_symlink()
    assert target.read_text() == "+ Season?\n  " + FOUND.answer + "\n"


@pytest.mark.parametrize(
    "reason", ["timeout", "agent_failed", "invalid_response", "executable_not_found"]
)
def test_failure_preserves_previous_answers_and_stops(
    tmp_path, monkeypatch, notifications, reason
):
    note = tmp_path / "questions.md"
    note.write_text("- First?\n- Second?\n- Third?\n")
    calls = []

    def check(question, **kwargs):
        calls.append(question)
        if len(calls) == 1:
            return FOUND
        # The earlier answer must already be on disk, not deferred to EOF.
        assert note.read_text().startswith("+ First?\n  " + FOUND.answer)
        raise AgentRunError(reason, "Cannot check")

    monkeypatch.setattr(ask_module, "check_question", check)
    with pytest.raises(ValueError, match=reason):
        run(note)
    assert calls == ["First?", "Second?"]
    assert note.read_text() == "+ First?\n  " + FOUND.answer + "\n- Second?\n- Third?\n"
    assert len(notifications) == 1
    assert notifications[0][0][0] == f"ask:{note}"
    assert notifications[0][1]["use_rare_mode"] is True


@pytest.mark.parametrize("result", [FOUND, PENDING])
def test_concurrent_edits_stop_without_overwriting(
    tmp_path, monkeypatch, notifications, result
):
    note = tmp_path / "questions.md"
    note.write_text("- First?\n- Second?\n")
    calls = []

    def check(question, **kwargs):
        calls.append(question)
        note.write_text("User changed this\n")
        return result

    monkeypatch.setattr(ask_module, "check_question", check)
    with pytest.raises(ValueError, match="source_changed"):
        run(note)
    assert note.read_text() == "User changed this\n"
    assert calls == ["First?"]


def test_atomic_write_rechecks_source(tmp_path, monkeypatch, notifications):
    note = tmp_path / "questions.md"
    note.write_text("- First?\n")
    monkeypatch.setattr(ask_module, "check_question", lambda *args, **kwargs: FOUND)
    real_write = ask_module.write_text_atomic

    def edit_before_write(path, text, **kwargs):
        note.write_text("Last-moment user edit\n")
        real_write(path, text, **kwargs)

    monkeypatch.setattr(ask_module, "write_text_atomic", edit_before_write)
    with pytest.raises(ValueError, match="source_changed"):
        run(note)
    assert note.read_text() == "Last-moment user edit\n"


def test_failed_write_keeps_earlier_progress(tmp_path, monkeypatch, notifications):
    note = tmp_path / "questions.md"
    note.write_text("- First?\n- Second?\n")
    monkeypatch.setattr(ask_module, "check_question", lambda *args, **kwargs: FOUND)
    real_write = ask_module.write_text_atomic
    writes = []

    def write(path, text, **kwargs):
        writes.append(path)
        if len(writes) == 2:
            raise OSError("Disk full")
        real_write(path, text, **kwargs)

    monkeypatch.setattr(ask_module, "write_text_atomic", write)
    with pytest.raises(ValueError, match="Disk full"):
        run(note)
    assert note.read_text() == "+ First?\n  " + FOUND.answer + "\n- Second?\n"
    assert len(notifications) == 1


@pytest.mark.parametrize("case", ["missing", "directory", "invalid_utf8", "timeout"])
def test_invalid_input_does_not_start_agent(tmp_path, monkeypatch, notifications, case):
    note = tmp_path / "questions.md"
    config = {}
    if case == "directory":
        note.mkdir()
    elif case == "invalid_utf8":
        note.write_bytes(b"\xff")
    elif case == "timeout":
        note.write_text("- Season?\n")
        config["ask-timeout-seconds"] = 0
    monkeypatch.setattr(
        ask_module,
        "check_question",
        lambda *args, **kwargs: pytest.fail("Agent must not start"),
    )
    with pytest.raises(ValueError):
        run(note, **config)
    assert len(notifications) == 1


def test_research_passes_only_question_and_today_to_agent(monkeypatch):
    captured = {}

    def agent(**kwargs):
        captured.update(kwargs)
        return {
            "found": True,
            "answer": "Вышел.\n  8 ноября.",
            "sources": ["https://example.com/release"],
        }

    monkeypatch.setattr(research, "run_web_agent", agent)
    result = research.check_question(
        "Новый сезон?", provider=AgentProvider.CODEX, model="", timeout_seconds=90
    )
    assert result.answer == "Вышел. 8 ноября."
    assert captured["task"] == {
        "question": "Новый сезон?",
        "today": date.today().isoformat(),
    }
    assert captured["timeout_seconds"] == 90
    assert "live web search" in captured["instructions"]
    assert "not merely announced" in captured["instructions"]


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
        {"found": "true", "answer": "Yes", "sources": ["https://example.com"]},
        {"found": 1, "answer": "Yes", "sources": ["https://example.com"]},
        {"found": True, "answer": "Yes", "sources": []},
        {"found": True, "answer": "", "sources": ["https://example.com"]},
        {"found": True, "answer": "a" * 301, "sources": ["https://example.com"]},
        {
            "found": True,
            "answer": "See https://example.com",
            "sources": ["https://example.com"],
        },
        {"found": True, "answer": "[Yes](news.md)", "sources": ["https://example.com"]},
        {
            "found": True,
            "answer": "--cmd something",
            "sources": ["https://example.com"],
        },
        {"found": True, "answer": "Yes", "sources": [None]},
        {"found": True, "answer": "Yes", "sources": ["file:///tmp/news"]},
        {"found": True, "answer": "Yes", "sources": ["https://"]},
        {"found": True, "answer": "Yes", "sources": ["https://["]},
        {
            "found": True,
            "answer": "Yes",
            "sources": ["https://user:password@example.com"],
        },
        {"found": False, "answer": "Not yet", "sources": []},
        {"found": False, "answer": "", "sources": ["https://example.com"]},
    ],
)
def test_invalid_research_response_is_an_error(value):
    with pytest.raises(AgentRunError) as error:
        parse_result(value)
    assert error.value.reason == "invalid_response"


def test_pending_response():
    assert parse_result({"found": False, "answer": "", "sources": []}) == PENDING


def test_oneshot_loads_ask_config_and_relative_path(
    tmp_path, monkeypatch, keep_test_logging
):
    note = tmp_path / "questions.md"
    note.write_text("- Season?\n")
    config = tmp_path / "config.txt"
    config.write_text(
        "--ask-provider claude\n--ask-model sonnet\n--ask-timeout-seconds 30\n--sys-notification-provider disable\n"
    )
    captured = {}

    def check(question, **kwargs):
        captured.update(kwargs)
        return FOUND

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_module, "check_question", check)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main_oneshot.py",
            "--sys-config-path",
            str(config),
            "--sys-modules",
            "ask",
            "--ask",
            "questions.md",
        ],
    )
    assert main_oneshot.main() == 0
    assert note.read_text() == "+ Season?\n  " + FOUND.answer + "\n"
    assert captured == {
        "provider": AgentProvider.CLAUDE,
        "model": "sonnet",
        "timeout_seconds": 30,
    }


def test_oneshot_failure_returns_nonzero(
    tmp_path, monkeypatch, notifications, keep_test_logging
):
    note = tmp_path / "questions.md"
    note.write_text("- Season?\n")
    config = tmp_path / "config.txt"
    config.write_text("")

    def fail(*args, **kwargs):
        raise AgentRunError("timeout", "Timed out")

    monkeypatch.setattr(ask_module, "check_question", fail)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main_oneshot.py",
            "--sys-config-path",
            str(config),
            "--sys-modules",
            "ask",
            "--ask",
            str(note),
        ],
    )
    assert main_oneshot.main() == 2
    assert note.read_text() == "- Season?\n"
