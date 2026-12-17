from __future__ import annotations

import os
import selectors
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Dict

from demon_lucy.modules.git.progress import PushProgress


class PushTimeout(subprocess.TimeoutExpired):
    def __init__(
        self,
        command: list[str],
        reason: str,
        progress: PushProgress,
        now: float,
    ) -> None:
        self.reason = reason
        self.stage = progress.stage
        self.elapsed_seconds = now - progress.started
        self.sent_bytes = progress.sent_bytes
        super().__init__(
            command,
            self.elapsed_seconds,
            output=progress.stdout,
            stderr=progress.stderr,
        )


def _terminate(process: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    process.wait()


def _read_progress(
    process: subprocess.Popen[bytes],
    progress: PushProgress,
    remaining: Callable[[], float],
) -> None:
    # Block in the kernel until a pipe is readable or the next deadline expires.
    # Git updates progress using bare CR, often without a newline for minutes.
    with selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ)
        streams.register(process.stderr, selectors.EVENT_READ)
        while streams.get_map():
            for key, _ in streams.select(remaining()):
                chunk = os.read(key.fd, 32768)
                if not chunk:
                    streams.unregister(key.fileobj)
                    continue
                progress.feed(
                    chunk, stderr=key.fileobj is process.stderr, now=time.monotonic()
                )


def _read_windows_progress(
    process: subprocess.Popen[bytes],
    progress: PushProgress,
    remaining: Callable[[], float],
) -> None:
    # Windows selectors only accept sockets. Keep one pending read per pipe.
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    readers = ThreadPoolExecutor(max_workers=2)
    try:
        pending = {
            readers.submit(pipe.read, 32768): pipe
            for pipe in (process.stdout, process.stderr)
        }
        while pending:
            done, _ = wait(pending, timeout=remaining(), return_when=FIRST_COMPLETED)
            for result in done:
                pipe = pending.pop(result)
                chunk = result.result()
                if chunk:
                    progress.feed(
                        chunk, stderr=pipe is process.stderr, now=time.monotonic()
                    )
                    pending[readers.submit(pipe.read, 32768)] = pipe
    finally:
        # On timeout the caller kills Git, unblocking any unfinished reads.
        readers.shutdown(wait=False, cancel_futures=True)


@dataclass(frozen=True)
class GitExecutor:
    repo_root: str
    environment: Dict[str, str]

    def run(
        self,
        arguments: list[str],
        timeout_seconds: float,
    ) -> subprocess.CompletedProcess[str]:
        command = ["git", *arguments]
        if os.name != "posix":
            return subprocess.run(
                command,
                cwd=self.repo_root,
                env=self.environment,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )

        with subprocess.Popen(
            command,
            cwd=self.repo_root,
            env=self.environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=timeout_seconds)
            except BaseException:
                _terminate(process)
                raise

        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    def run_push(
        self,
        arguments: list[str],
        *,
        timeout_seconds: float,
        adaptive: bool,
        nice: int,
        event_id: str = "",
    ) -> subprocess.CompletedProcess[str]:
        command = ["git", *arguments]
        if nice > 0 and sys.platform.startswith(("linux", "android")):
            # Let nice exec Git in the new session. preexec_fn is unsafe in a
            # multi-threaded daemon and changing the parent would slow commits.
            launcher = shutil.which("nice", path=self.environment.get("PATH"))
            if launcher:
                command = [launcher, "-n", str(nice), *command]

        progress = PushProgress(self.repo_root, time.monotonic(), event_id)

        def remaining() -> float:
            deadline, reason = progress.deadline(timeout_seconds, adaptive)
            now = time.monotonic()
            if now >= deadline:
                raise PushTimeout(command, reason, progress, now)
            return deadline - now

        with subprocess.Popen(
            command,
            cwd=self.repo_root,
            env=self.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=os.name == "posix",
        ) as process:
            try:
                if os.name == "posix":
                    _read_progress(process, progress, remaining)
                else:
                    _read_windows_progress(process, progress, remaining)
                # Pipes may close before Git (e.g. a hook) actually exits.
                wait_timeout = remaining()
                try:
                    process.wait(timeout=wait_timeout)
                except subprocess.TimeoutExpired:
                    _, reason = progress.deadline(timeout_seconds, adaptive)
                    raise PushTimeout(
                        command, reason, progress, time.monotonic()
                    ) from None
            except BaseException as exc:
                _terminate(process)
                if isinstance(exc, PushTimeout):
                    progress.log(
                        time.monotonic(),
                        "git.push_finished",
                        status="timeout",
                        reason=exc.reason,
                    )
                raise

        progress.log(
            time.monotonic(),
            "git.push_finished",
            status="ok" if process.returncode == 0 else "failed",
            returncode=process.returncode,
        )
        return subprocess.CompletedProcess(
            command, process.returncode, progress.stdout, progress.stderr
        )


def combined_output(result: subprocess.CompletedProcess[str]) -> str:
    return ((result.stderr or "") + "\n" + (result.stdout or "")).strip()
