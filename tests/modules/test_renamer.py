from __future__ import annotations

import codecs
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


@pytest.mark.parametrize(
    ("setting", "name", "content", "expected"),
    [
        ("", "fp-lib-table", "(fp_lib_table)\n", "fp-lib-table"),
        ("", "sym-lib-table", "", "sym-lib-table"),
        ("", "fp-lib-table-copy", "", "fp-lib-table-copy.md"),
        ("", "fp-lib-table", "--rename-auto-exclude-names\n", "fp-lib-table"),
        ("", "sym-lib-table", "--rename manual.md\n", "manual.md"),
        ("--rename-auto-exclude-names custom", "fp-lib-table", "", "fp-lib-table.md"),
        ("--rename-auto-exclude-names", "sym-lib-table", "", "sym-lib-table.md"),
        ('--rename-auto-exclude-names x.txt "my file"', "my file", "text", "my file"),
        ('--rename-auto-exclude-names x.txt "my file"', "x.txt", "text", "x.txt"),
    ],
    ids=[
        "kicad-footprints",
        "empty-kicad-symbols",
        "exact-name",
        "config-only",
        "manual-rename",
        "replace-list",
        "clear-list",
        "quoted-name",
        "one-letter",
    ],
)
def test_rename_auto_exclusions_from_config(
    tmp_path: Path, setting: str, name: str, content: str, expected: str, caplog
) -> None:
    root = tmp_path / "watched"
    project = root / "project"
    project.mkdir(parents=True)
    config = tmp_path / "test.cfg"
    config.write_text(
        f'--sys-watch-paths "{root}"\n--sys-notification-provider disable\n'
        f"--rename-auto\n{setting}\n"
    )
    args = _parse_config_args(
        str(config),
        DEMON_LUCY_STARTUP_TEMPLATE,
        deferred_template=DEMON_LUCY_DEFERRED_TEMPLATE,
    )
    manager = ModuleManager([Renamer()], args)
    source = project / name
    source.write_text(content, encoding="utf-8")
    with caplog.at_level("INFO"):
        manager.run(str(source), FileCreatedEvent(str(source)), event_id="evt-exclude")

    assert list(project.iterdir()) == [project / expected]
    assert (project / expected).read_text(encoding="utf-8") == content
    assert ("reason=excluded_name" in caplog.text) == (name == expected)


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


@pytest.mark.parametrize(
    ("name", "content", "reason"),
    [
        ("data_0", b"SQLite format 3\x00", "binary_content"),
        ("f.png", b"\x89PNG\r\n\x1a\n", "invalid_encoding"),
        ("cache", b"header\x01payload", "binary_content"),
        ("index", b"a" * 65536 + b"\0", "binary_content"),
        ("partial", b"text\xf0\x9f", "invalid_encoding"),
        ("partial16", codecs.BOM_UTF16_LE + b"\x00\xd8", "invalid_encoding"),
        ("partial32", codecs.BOM_UTF32_BE + b"\x00\x00\x01", "invalid_encoding"),
        (
            "control16",
            codecs.BOM_UTF16_BE + "a\0b".encode("utf-16-be"),
            "binary_content",
        ),
        (
            "control32",
            codecs.BOM_UTF32_LE + "a\x01b".encode("utf-32-le"),
            "binary_content",
        ),
        ("unmarked16", "draft".encode("utf-16-le"), "binary_content"),
        ("unmarked32", "draft".encode("utf-32-be"), "binary_content"),
    ],
    ids=[
        "nul",
        "one-letter-png",
        "control",
        "late-nul",
        "truncated-utf8",
        "unpaired-surrogate",
        "truncated-utf32",
        "nul-utf16",
        "control-utf32",
        "no-bom-utf16",
        "no-bom-utf32",
    ],
)
def test_rename_auto_skips_non_text_without_notifying(
    tmp_path: Path, name: str, content: bytes, reason: str, caplog, monkeypatch
) -> None:
    source = tmp_path / name
    source.write_bytes(content)
    module = Renamer()
    ctx = make_context(
        str(source),
        [*DEMON_LUCY_STARTUP_TEMPLATE, *module.template],
        {"sys-watch-paths": [str(tmp_path)], "rename-auto": True},
        event=FileCreatedEvent(str(source)),
    )
    monkeypatch.setattr(
        renamer_mod, "safe_notify", lambda *a, **kw: pytest.fail("unexpected popup")
    )
    with caplog.at_level("INFO"):
        result = module.created(
            ctx, System(global_template=module.template, modules=[module])
        )

    assert result is None
    assert list(tmp_path.iterdir()) == [source]
    assert source.read_bytes() == content
    assert "renamer.skip" in caplog.text
    assert f"reason={reason}" in caplog.text
    assert f"id={ctx.event_id}" in caplog.text


@pytest.mark.parametrize(
    ("marker", "encoding", "padding"),
    [
        (b"", "utf-8", 65535),
        (codecs.BOM_UTF8, "utf-8", 65532),
        (codecs.BOM_UTF16_LE, "utf-16-le", 32766),
        (codecs.BOM_UTF16_BE, "utf-16-be", 32766),
        (codecs.BOM_UTF32_LE, "utf-32-le", 16383),
        (codecs.BOM_UTF32_BE, "utf-32-be", 16383),
    ],
)
def test_rename_auto_preserves_unicode_across_chunks(
    tmp_path: Path, marker: bytes, encoding: str, padding: int
) -> None:
    source = tmp_path / "заметка"
    # Split the UTF-8 sequence or UTF-16 surrogate pair across two reads.
    content = marker + ("a" * padding + "🌍\r\n\tПривет\n").encode(encoding)
    source.write_bytes(content)

    result = Renamer()._apply_auto_on_create(
        path=str(source), enabled=True, extension="md"
    )

    assert result is not None
    assert source.with_suffix(".md").read_bytes() == content


def test_renamer_only_reads_nonempty_auto_candidates(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        renamer_mod,
        "open_file_no_follow",
        lambda *a, **kw: pytest.fail("unexpected read"),
    )
    module = Renamer()
    empty = tmp_path / "draft"
    empty.touch()
    module._apply_auto_on_create(path=str(empty), enabled=True, extension="md")
    assert empty.with_suffix(".md").read_bytes() == b""

    image = tmp_path / "image.png"
    image.write_bytes(b"\x89PNG")
    assert (
        module._apply_auto_on_create(path=str(image), enabled=True, extension="md")
        is None
    )
    module._apply_manual(path=str(image), new_name="picture.png")
    assert (tmp_path / "picture.png").read_bytes() == b"\x89PNG"


@pytest.mark.parametrize("replace", [False, True], ids=["unreadable", "replaced"])
def test_rename_auto_skips_unreadable_or_replaced_source(
    tmp_path: Path, monkeypatch, replace: bool, caplog
) -> None:
    source = tmp_path / "draft"
    source.write_bytes(b"text")
    original_open = renamer_mod.open_file_no_follow

    def open_source(*args, **kwargs):
        if not replace:
            raise PermissionError()
        fd = original_open(*args, **kwargs)
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"\x00bin")
        replacement.replace(source)
        return fd

    monkeypatch.setattr(renamer_mod, "open_file_no_follow", open_source)
    with caplog.at_level("INFO"):
        result = Renamer()._apply_auto_on_create(
            path=str(source), enabled=True, extension="md"
        )
    assert result is None
    assert source.read_bytes() == (b"\x00bin" if replace else b"text")
    assert ("reason=file_changed" if replace else "reason=unreadable") in caplog.text


def test_apply_auto_on_create_renames_one_letter_text_file(tmp_path: Path, monkeypatch):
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


def test_apply_auto_on_create_adds_default_extension_to_extensionless_text_file(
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
