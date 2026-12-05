from __future__ import annotations

import os
import signal
import subprocess
from dataclasses import dataclass
from typing import Dict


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
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise

        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def combined_output(result: subprocess.CompletedProcess[str]) -> str:
    return ((result.stderr or "") + "\n" + (result.stdout or "")).strip()
