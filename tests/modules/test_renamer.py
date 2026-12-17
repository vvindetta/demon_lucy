from __future__ import annotations

import os
import socket
from datetime import datetime
from pathlib import Path

import pytest
from watchdog.events import FileCreatedEvent, FileModifiedEvent, FileMovedEvent

from demon_lucy.file_handler import FileHandler
from demon_lucy.lib.args.parser import parse_args
from demon_lucy.lib.args.sources import _parse_config_args
from demon_lucy.module_manager import ModuleManager
import demon_lucy.modules.renamer as renamer_mod
from demon_lucy.modules.abstract_module import System
from demon_lucy.modules.archive import Archive, notify as archive_notify
from demon_lucy.modules.renamer import Renamer
from demon_lucy.runtime import DEMON_LUCY_DEFERRED_TEMPLATE, DEMON_LUCY_STARTUP_TEMPLATE
from tests.args_support import make_context


def test_rename_auto_format_defaults_to_markdown():
    parsed = parse_args(args=[], template=Renamer.template)

    assert parsed.unknown == ()
    assert parsed.require("rename-auto-format").value == "md"


def test_modified_returns_context_with_renamed_path(tmp_path: Path) -> None:
    old_path = tmp_path / "old.md"
    new_path = tmp_path / "new.md"
    old_path.write_text("x\n", encoding="utf-8")
    module = Renamer()
    ctx = make_context(
        str(old_path),
        [*DEMON_LUCY_STARTUP_TEMPLATE, *module.template],
        {"rename": "new.md"},
    )

    result = module.modified(
        ctx,
        System(global_template=module.template, modules=[module]),
    )

    assert result is not None
    assert result.context.path == str(new_path)
    assert result.changed == {str(old_path): 1, str(new_path): 1}


@pytest.mark.parametrize(
    ("target_exists", "expected_changed"),
    [
        (False, True),
        (True, False),
    ],
)
def test_apply_manual_rename_behaviour(
    tmp_path: Path, target_exists: bool, expected_changed: bool
):
    old_path = tmp_path / "old.md"
    new_path = tmp_path / "new.md"
    old_path.write_text("x\n", encoding="utf-8")
    if target_exists:
        new_path.write_text("y\n", encoding="utf-8")

    module = Renamer()
    changed = module._apply_manual(path=str(old_path), new_name="new.md")

    assert (changed is not None) is expected_changed
    assert new_path.exists()
    if expected_changed:
        assert not old_path.exists()
    else:
        assert old_path.exists()


def test_apply_auto_on_create_renames_any_one_letter_file_with_default_format(
    tmp_path: Path, monkeypatch
):
    class _FakeDatetime:
        @classmethod
        def now(cls):
            return datetime(2026, 4, 21, 10, 30, 0)

    monkeypatch.setattr(renamer_mod, "datetime", _FakeDatetime)

    old_path = tmp_path / "x.md"
    old_path.write_text("x\n", encoding="utf-8")

    module = Renamer()
    changed = module._apply_auto_on_create(
        path=str(old_path),
        enabled=True,
        extension="txt",
    )

    assert changed is not None
    assert (tmp_path / "21-04.txt").exists()
    assert not old_path.exists()


def test_apply_auto_on_create_adds_extension_to_extensionless_file(
    tmp_path: Path, monkeypatch
):
    class _FakeDatetime:
        @classmethod
        def now(cls):
            return datetime(2026, 4, 21, 10, 30, 0)

    monkeypatch.setattr(renamer_mod, "datetime", _FakeDatetime)

    old_path = tmp_path / "m"
    old_path.write_text("x\n", encoding="utf-8")

    module = Renamer()
    changed = module._apply_auto_on_create(
        path=str(old_path),
        enabled=True,
        extension="org",
    )

    assert changed is not None
    assert (tmp_path / "m.org").exists()
    assert not old_path.exists()


def test_apply_auto_on_create_rejects_filename_format(tmp_path: Path, monkeypatch):
    class _FakeDatetime:
        @classmethod
        def now(cls):
            return datetime(2026, 4, 21, 10, 30, 0)

    monkeypatch.setattr(renamer_mod, "datetime", _FakeDatetime)

    old_path = tmp_path / "n"
    old_path.write_text("x\n", encoding="utf-8")

    module = Renamer()
    changed = module._apply_auto_on_create(
        path=str(old_path),
        enabled=True,
        extension="%Y-%m-%d.md",
    )

    assert changed is None
    assert old_path.exists()
    assert not (tmp_path / "2026-04-21.md").exists()


def test_apply_auto_on_create_adds_default_extension_to_any_extensionless_file(
    tmp_path: Path, monkeypatch
):
    class _FakeDatetime:
        @classmethod
        def now(cls):
            return datetime(2026, 4, 21, 10, 30, 0)

    monkeypatch.setattr(renamer_mod, "datetime", _FakeDatetime)

    txt_path = tmp_path / "txt"
    txt_path.write_text("x\n", encoding="utf-8")

    module = Renamer()
    changed = module._apply_auto_on_create(
        path=str(txt_path),
        enabled=True,
        extension="md",
    )

    assert changed is not None
    assert not txt_path.exists()
    assert (tmp_path / "txt.md").exists()
    assert not (tmp_path / "21-04.md").exists()


def test_apply_auto_on_create_adds_suffix_when_extension_target_exists(
    tmp_path: Path, monkeypatch
):
    class _FakeDatetime:
        @classmethod
        def now(cls):
            return datetime(2026, 4, 21, 10, 30, 45, 123456)

    monkeypatch.setattr(renamer_mod, "datetime", _FakeDatetime)

    old_path = tmp_path / "note"
    old_path.write_text("x\n", encoding="utf-8")
    (tmp_path / "note.md").write_text("existing\n", encoding="utf-8")

    module = Renamer()
    changed = module._apply_auto_on_create(
        path=str(old_path),
        enabled=True,
        extension="md",
    )

    assert changed is not None
    assert not old_path.exists()
    assert (tmp_path / "note-1030.md").exists()


def test_apply_auto_on_create_adds_more_time_precision_until_name_is_free(
    tmp_path: Path, monkeypatch
):
    class _FakeDatetime:
        @classmethod
        def now(cls):
            return datetime(2026, 4, 21, 10, 30, 45, 123456)

    monkeypatch.setattr(renamer_mod, "datetime", _FakeDatetime)

    for name in (
        "21-04.txt",
        "21-04-1030.txt",
        "21-04-103045.txt",
        "21-04-103045-123456.txt",
        "21-04-103045-001.txt",
    ):
        (tmp_path / name).write_text("existing\n", encoding="utf-8")

    old_path = tmp_path / "z.md"
    old_path.write_text("x\n", encoding="utf-8")

    module = Renamer()
    changed = module._apply_auto_on_create(
        path=str(old_path),
        enabled=True,
        extension="txt",
    )

    assert changed is not None
    assert (tmp_path / "21-04-103045-002.txt").exists()
    assert not old_path.exists()


@pytest.mark.parametrize("outside", [True, False])
@pytest.mark.parametrize("action", ["created", "modified", "moved"])
def test_original_link_or_move_destination_is_never_renamed(
    tmp_path: Path, caplog, action: str, outside: bool
) -> None:
    watched = tmp_path / "watched"
    watched.mkdir()
    target = (tmp_path if outside else watched) / "target"
    target.write_text("original\n")
    link = watched / "link"
    link.symlink_to(target)
    events = {
        "created": FileCreatedEvent(str(link)),
        "modified": FileModifiedEvent(str(link)),
        "moved": FileMovedEvent(str(watched / ".temp"), str(link)),
    }
    module = Renamer()
    # The manager passes a resolved path alongside the original event.
    ctx = make_context(
        str(target),
        [*DEMON_LUCY_STARTUP_TEMPLATE, *module.template],
        {
            "sys-watch-paths": [str(watched)],
            "rename-auto": True,
            "rename": None if action == "created" else "new.md",
        },
        event=events[action],
    )
    with caplog.at_level("INFO"):
        result = getattr(module, action)(
            ctx, System(global_template=module.template, modules=[module])
        )
    assert result is None
    assert "reason=symlink" in caplog.text
    assert link.is_symlink() and link.read_text() == "original\n"
    assert not target.with_suffix(".md").exists()


@pytest.mark.parametrize("manual", [True, False])
def test_rename_checks_effective_watch_root(tmp_path: Path, manual: bool) -> None:
    watched = tmp_path / "watch"
    watched.mkdir()
    source = tmp_path / "watch-other" / "target"
    source.parent.mkdir()
    source.touch()
    module = Renamer()
    ctx = make_context(
        str(source),
        [*DEMON_LUCY_STARTUP_TEMPLATE, *module.template],
        {
            "sys-watch-paths": [str(watched)],
            "rename-auto": True,
            "rename": "new.md" if manual else None,
        },
        event=FileCreatedEvent(str(source)),
    )
    assert (
        module.created(ctx, System(global_template=module.template, modules=[module]))
        is None
    )
    assert source.is_file()


def test_dangling_destination_is_occupied(tmp_path: Path) -> None:
    source = tmp_path / "draft"
    source.touch()
    dest = tmp_path / "draft.md"
    dest.symlink_to(tmp_path / "absent")
    module = Renamer()
    assert module._apply_manual(path=str(source), new_name=dest.name) is None
    result = module._apply_auto_on_create(
        path=str(source), enabled=True, extension="md"
    )
    assert result is not None
    assert Path(result[0]).is_file()
    assert Path(result[0]).name.startswith("draft-")
    assert dest.is_symlink()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires FIFOs")
def test_neither_rename_mode_moves_fifo_or_missing_file(tmp_path: Path) -> None:
    source = tmp_path / "pipe"
    os.mkfifo(source)
    module = Renamer()
    for candidate in (source, tmp_path / "gone"):
        assert module._apply_manual(path=str(candidate), new_name="new.md") is None
        assert (
            module._apply_auto_on_create(
                path=str(candidate), enabled=True, extension="md"
            )
            is None
        )
    assert source.is_fifo()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="requires Unix sockets")
def test_chromium_socket_and_normal_save_through_file_handler(
    tmp_path: Path,
    monkeypatch,
    caplog,
) -> None:
    monkeypatch.chdir(tmp_path)
    root = tmp_path / "watched"
    profile = root / ".preview" / "profile"
    profile.mkdir(parents=True)
    config = tmp_path / "test.cfg"
    config.write_text(
        f'--sys-watch-paths "{root}"\n'
        "--sys-notification-provider disable\n--rename-auto\n"
        "--archive-auto-pair one.md old.md 1\n"
        "--archive-auto-pair two.md past.md 1\n"
    )
    args = _parse_config_args(
        str(config),
        DEMON_LUCY_STARTUP_TEMPLATE,
        deferred_template=DEMON_LUCY_DEFERRED_TEMPLATE,
    )
    manager = ModuleManager([Archive(), Renamer()], args)
    handler = FileHandler(manager, open_cooldown_seconds=0)
    monkeypatch.setattr(
        archive_notify, "safe_notify", lambda *a, **kw: pytest.fail("unexpected popup")
    )
    target = tmp_path / "SingletonSocket"
    link = profile / target.name
    with caplog.at_level("INFO"), socket.socket(socket.AF_UNIX) as sock:
        sock.bind(target.name)
        link.symlink_to(target)
        handler.on_created(FileCreatedEvent(str(link)))
        assert link.is_socket() and link.is_symlink() and target.is_socket()
        assert not target.with_suffix(".md").exists()
        assert caplog.text.count("archive.skip") == 1
        assert f"src={link}" in caplog.text
        assert f"target={target}" in caplog.text
        assert "status=ok" in caplog.text
        assert "archive.security_blocked" not in caplog.text

        # Hidden parents remain eligible. The archive module must use the new
        # current path after Renamer changes the original event filename.
        caplog.clear()
        normal = profile / "draft"
        normal.touch()
        handler.on_created(FileCreatedEvent(str(normal)))
        assert normal.with_suffix(".md").is_file()
        assert "archive.skip" not in caplog.text
        assert "status=ok" in caplog.text
        assert "event.error" not in caplog.text
