"""Read Git's carriage-return progress stream without keeping its history."""

from __future__ import annotations

import logging
import re

from demon_lucy.lib.logfmt import log_record

logger = logging.getLogger(__name__)

_LOG_INTERVAL = 30.0
_IDLE_SECONDS = {"connect": 30.0, "pack": 120.0, "write": 120.0, "server": 300.0}
_STAGES = ("connect", "pack", "write", "server")
_MAX_OUTPUT = 64 * 1024
_PHASES = {
    b"Enumerating objects": "pack",
    b"Counting objects": "pack",
    b"Compressing objects": "pack",
    b"Writing objects": "write",
    b"Resolving deltas": "server",
    b"Checking objects": "server",
}
_UNITS = {
    unit: 1024**i for i, unit in enumerate((b"bytes", b"KiB", b"MiB", b"GiB", b"TiB"))
}
_AMOUNT = rb"(\d{1,20}(?:\.\d+)?)\s+(" + b"|".join(_UNITS) + rb")"
_PROGRESS = re.compile(
    rb"^(?:remote:\s*)?(" + b"|".join(_PHASES) + rb"):\s*"
    rb"(?:\d+%\s*\()?(\d{1,20})(?:/\d+\))?(?=,|\s|$)"
    rb"(?:,\s*" + _AMOUNT + rb"(?:\s*\|\s*" + _AMOUNT + rb"/s)?)?"
)


class PushProgress:
    def __init__(self, repo_root: str, started: float, event_id: str = "") -> None:
        self.repo_root = repo_root
        self.event_id = event_id
        self.started = self.last_progress = self._last_log = started
        self.stage = "connect"
        self.sent_bytes = 0
        self._counts: dict[bytes, int] = {}
        self._partial = b""
        self._errors = bytearray()
        self._output = bytearray()

    @property
    def stdout(self) -> str:
        return self._output.decode(errors="replace")

    @property
    def stderr(self) -> str:
        return (self._errors + self._partial)[-_MAX_OUTPUT:].decode(errors="replace")

    def deadline(self, total_seconds: float, adaptive: bool) -> tuple[float, str]:
        limit = self.started + total_seconds
        idle = self.last_progress + _IDLE_SECONDS[self.stage]
        if adaptive and idle < limit:
            return idle, self.stage if self.stage in ("connect", "server") else "idle"
        return limit, "total"

    def feed(self, chunk: bytes, *, stderr: bool, now: float) -> None:
        if not stderr:
            self._output.extend(chunk)
            del self._output[:-_MAX_OUTPUT]
            return

        lines = re.split(rb"[\r\n]", self._partial + chunk)
        self._partial = lines.pop()[-_MAX_OUTPUT:]
        for line in lines:
            if line and not self._observe(line.strip(), now):
                self._errors.extend(line + b"\n")
                del self._errors[:-_MAX_OUTPUT]

    def _observe(self, line: bytes, now: float) -> bool:
        # A repeated percentage or changing throughput alone is not progress.
        # Git can spend minutes writing a single large, compressed object.
        match = _PROGRESS.match(line)
        if not match:
            return False
        phase, count, size, unit, speed, speed_unit = match.groups()
        stage = _PHASES[phase]
        if line.startswith(b"remote:") and stage != "server":
            return False
        objects = int(count)
        sent = int(float(size) * _UNITS[unit]) if size and stage == "write" else 0
        if stage == "write" and b", done." in line:
            stage = "server"
        if _STAGES.index(stage) < _STAGES.index(self.stage):
            return True
        if (
            stage == self.stage
            and objects <= self._counts.get(phase, -1)
            and sent <= self.sent_bytes
        ):
            return True
        self.stage = stage
        self._counts[phase] = max(objects, self._counts.get(phase, 0))
        self.sent_bytes = max(sent, self.sent_bytes)
        self.last_progress = now
        if now - self._last_log >= _LOG_INTERVAL:
            rate = float(speed) * _UNITS[speed_unit] / 1024**2 if speed else None
            self.log(now, "git.push_progress", speed_mib_s=rate)
            self._last_log = now
        return True

    def log(self, now: float, action: str, **fields) -> None:
        logger.info(
            log_record(
                action,
                id=self.event_id or None,
                repo=self.repo_root,
                stage=self.stage,
                duration_seconds=now - self.started,
                sent_bytes=self.sent_bytes,
                sent_mib=self.sent_bytes / 1024**2 if self.sent_bytes else None,
                **fields,
            )
        )
