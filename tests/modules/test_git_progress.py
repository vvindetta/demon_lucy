from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time

import pytest

from demon_lucy.modules.git import executor, progress
from demon_lucy.modules.git.executor import GitExecutor, PushTimeout
from demon_lucy.modules.git.progress import PushProgress


def test_watchdog_tracks_git_phases_and_separate_total_deadline():
    monitor = PushProgress("/repo", started=1.0)
    assert monitor.deadline(3600, True) == (31, "connect")
    monitor.feed(b"remote: hello\n", stderr=True, now=25)
    assert monitor.deadline(3600, True) == (31, "connect")
    monitor.feed(b"Enumerating objects: 100, done.\n", stderr=True, now=26)
    assert monitor.deadline(3600, True) == (146, "idle")
    monitor.feed(b"Counting objects:  90% (90/100)\r", stderr=True, now=80)
    monitor.feed(b"Compressing objects:  2% (1/50)\r", stderr=True, now=120)
    assert monitor.deadline(3600, True) == (240, "idle")
    monitor.feed(b"Writing objects:  50% (1/2), 3.56 Mi", stderr=True, now=200)
    assert monitor.last_progress == 120
    monitor.feed(b"B | 686.00 KiB/s\r", stderr=True, now=201)
    assert monitor.stage == "write"
    assert monitor.sent_bytes == int(3.56 * 1024**2)
    assert monitor.deadline(3600, True) == (321, "idle")
    monitor.feed(
        b"Writing objects: 100% (2/2), 426.83 MiB | 769.00 KiB/s, done.\n",
        stderr=True,
        now=302,
    )
    assert monitor.deadline(3600, True) == (602, "server")
    monitor.feed(b"remote: Resolving deltas:  1% (2/200)\r", stderr=True, now=578)
    assert monitor.deadline(3600, True) == (878, "server")
    assert monitor.deadline(600, True) == (601, "total")
    assert monitor.deadline(600, False) == (601, "total")
    assert monitor.deadline(3600, False) == (3601, "total")
    assert monitor.stderr == "remote: hello\n"


def test_slow_large_object_counts_bytes_once_and_logs_at_most_every_30s(caplog):
    monitor = PushProgress("/repo", started=0.0, event_id="evt-123")
    with caplog.at_level(logging.INFO):
        for second in range(1, 579):
            monitor.feed(
                f"Writing objects: 12% (737/5707), {second} KiB | 800 KiB/s\r".encode(),
                stderr=True,
                now=second,
            )
            assert monitor.deadline(3600, True) == (second + 120, "idle")
    assert monitor.sent_bytes == 578 * 1024
    assert len(caplog.messages) == 578 // 30
    assert all("git.push_progress | id=evt-123" in line for line in caplog.messages)
    assert all("speed_mib_s=0.8" in line for line in caplog.messages)
    for data in (
        b"Writing objects: 12% (737/5707), 578 KiB | 20 KiB/s\r",
        b"Writing objects: 12% (735/5707), 577 KiB | 3 KiB/s\r",
        b"Counting objects: 100% (5707/5707), done.\n",
        b"remote: Writing objects: 12% (738/5707), 5 GiB\r",
        b"remote: Waiting...\n",
    ):
        monitor.feed(data, stderr=True, now=650)
    assert monitor.sent_bytes == 578 * 1024
    assert monitor.deadline(3600, True) == (698, "idle")


def test_unterminated_or_non_utf8_output_is_bounded_and_keeps_last_error():
    monitor = PushProgress("/repo", started=0.0)
    for _ in range(20):
        monitor.feed(b"x" * 32768, stderr=True, now=1)
        monitor.feed(b"y" * 32768, stderr=False, now=1)
    monitor.feed(b"\r\nfatal: \xffconnection lost", stderr=True, now=2)
    monitor.feed(b"\n!\trefs/heads/main\t[rejected]\n", stderr=False, now=2)
    assert monitor.stderr.endswith("connection lost")
    assert monitor.stdout.endswith("[rejected]\n")
    assert len(monitor.stderr) <= 65536
    assert len(monitor.stdout) <= 65536
    assert monitor.deadline(3600, True) == (30.0, "connect")


def test_timeout_deadline_is_reset_by_byte_progress_on_live_pipe(fake_git, monkeypatch):
    git = fake_git(
        "for i in range(10):\n"
        "    os.write(2, f'Writing objects: 12% (1/8), {i} KiB\\r'.encode())\n"
        "    time.sleep(0.05)\n"
    )
    monkeypatch.setitem(progress._IDLE_SECONDS, "write", 0.35)
    result = git.run_push(["push"], timeout_seconds=5, adaptive=True, nice=0)
    assert result.returncode == 0
    assert result.stderr == ""


@pytest.fixture
def fake_git(tmp_path):
    if os.name != "posix":
        pytest.skip("Uses a POSIX shebang for the fixture")

    def install(body):
        path = tmp_path / "git"
        path.write_text(f"#!{sys.executable}\nimport os, sys, time\n" + body)
        path.chmod(0o755)
        environment = dict(
            os.environ, PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
        )
        return GitExecutor(str(tmp_path), environment)

    return install


@pytest.mark.parametrize("windows_reader", [False, True])
def test_both_pipes_are_drained_without_waiting_for_newlines(
    fake_git, monkeypatch, windows_reader, caplog
):
    if windows_reader:
        monkeypatch.setattr(executor, "_read_progress", executor._read_windows_progress)
    git = fake_git(
        "for i in range(2048):\n"
        "    os.write(1, b'out' * 128)\n"
        "    os.write(2, ('Writing objects: 12%% (1/8), %s KiB\\r' % (i+1)).encode())\n"
        "os.write(1, b'\\n!\\trefs/heads/main\\t[remote rejected]\\n')\n"
        "os.write(2, b'remote: hook declined')\n"
        "sys.exit(1)\n"
    )
    with caplog.at_level(logging.INFO):
        result = git.run_push(["push"], timeout_seconds=5, adaptive=True, nice=0)
    assert result.returncode == 1
    assert result.stdout.endswith("[remote rejected]\n")
    assert result.stderr == "remote: hook declined"
    assert "git.push_finished" in caplog.text
    assert "sent_bytes=2097152" in caplog.text


@pytest.mark.parametrize(
    ("body", "stage", "reason"),
    [
        ("time.sleep(10)", "connect", "connect"),
        ("os.close(1)\nos.close(2)\ntime.sleep(10)", "connect", "connect"),
        (
            "while True:\n"
            "    os.write(2, b'Writing objects: 12% (1/8), 5 KiB\\r')\n"
            "    time.sleep(0.01)\n",
            "write",
            "idle",
        ),
        (
            "os.write(2, b'Writing objects: 100% (1/1), done.\\n')\ntime.sleep(10)",
            "server",
            "server",
        ),
    ],
)
def test_executor_expires_on_no_real_progress(
    fake_git, monkeypatch, body, stage, reason
):
    git = fake_git(body)
    monkeypatch.setitem(progress._IDLE_SECONDS, stage, 0.2)
    with pytest.raises(PushTimeout) as caught:
        git.run_push(["push"], timeout_seconds=5, adaptive=True, nice=0)
    assert caught.value.stage == stage
    assert caught.value.reason == reason
    assert caught.value.elapsed_seconds < 4
    if stage == "write":
        assert caught.value.sent_bytes == 5120


def test_explicit_timeout_overrides_idle_and_kills_child_group(
    fake_git, tmp_path, monkeypatch
):
    import fcntl

    monkeypatch.setitem(progress._IDLE_SECONDS, "connect", 0.01)
    child = (
        "import fcntl, time\n"
        "with open('child.lock', 'w') as lock:\n"
        "    fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "    time.sleep(10)\n"
    )
    git = fake_git(
        f"import subprocess\nsubprocess.run([sys.executable, '-c', {child!r}])\n"
    )
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        git.run_push(["push"], timeout_seconds=0.6, adaptive=False, nice=0)
    assert caught.value.reason == "total"
    assert caught.value.elapsed_seconds >= 0.59
    with (tmp_path / "child.lock").open() as lock:
        deadline = time.monotonic() + 1
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    pytest.fail("The timeout left a live child holding the lock")
                time.sleep(0.01)


@pytest.mark.skipif(
    not sys.platform.startswith(("linux", "android")) or not shutil.which("nice"),
    reason="requires nice on Linux or Android",
)
def test_nice_applies_to_push_only(fake_git):
    git = fake_git("print(os.nice(0))\n")
    parent = os.nice(0)
    result = git.run_push(["push"], timeout_seconds=5, adaptive=True, nice=7)
    assert int(result.stdout) == min(parent + 7, 19)
    assert int(git.run(["status"], timeout_seconds=5).stdout) == parent
    assert os.nice(0) == parent


@pytest.mark.skipif(not shutil.which("git"), reason="requires installed Git")
def test_real_git_progress_and_up_to_date_push_are_local_only(tmp_path, caplog):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_ALLOW_PROTOCOL="file",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        LC_ALL="C",
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    git = GitExecutor(str(repo), env)
    remote = tmp_path / "origin.git"
    git.run(["init", "--bare", str(remote)], timeout_seconds=5).check_returncode()
    git.run(["init"], timeout_seconds=5).check_returncode()
    (repo / "file").write_bytes(os.urandom(4096))
    git.run(["add", "file"], timeout_seconds=5).check_returncode()
    git.run(
        [
            "-c",
            "user.name=Lucy",
            "-c",
            "user.email=lucy@example.invalid",
            "commit",
            "-m",
            "test",
        ],
        timeout_seconds=5,
    ).check_returncode()
    command = [
        "-c",
        "pack.threads=2",
        "push",
        "--progress",
        "--porcelain",
        str(remote),
        "HEAD:refs/heads/test",
    ]
    with caplog.at_level(logging.INFO):
        first = git.run_push(
            command, timeout_seconds=10, adaptive=True, nice=5, event_id="evt-upload"
        )
        second = git.run_push(
            command,
            timeout_seconds=10,
            adaptive=True,
            nice=5,
            event_id="evt-up-to-date",
        )
    first.check_returncode()
    second.check_returncode()
    assert "[new branch]" in first.stdout
    assert "[up to date]" in second.stdout
    assert "Writing objects" not in first.stderr
    assert "git.push_finished | id=evt-upload" in caplog.text
    assert "stage=server" in caplog.text
    assert "git.push_finished | id=evt-up-to-date" in caplog.text
