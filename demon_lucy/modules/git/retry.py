"""Per-repository backoff shared by all events in a background sync."""

from __future__ import annotations

from dataclasses import dataclass

from demon_lucy.modules.git.types import _RepoBatch

# After exhausting the retry budget, a stream of saves must not start a new
# compression job on every event. No thread runs just to expire this pause.
_FAILURE_COOLDOWN_SECONDS = 300.0


@dataclass(frozen=True)
class Failure:
    reason: str
    summary: str = ""
    details: str = ""
    permanent: bool = False


@dataclass
class Retry:
    failures: int = 0
    deadline: float = 0.0
    retry_at: float = 0.0
    delay: float = 0.0

    def schedule(
        self, batch: _RepoBatch, failure: Failure, now: float, *, started: float
    ) -> bool:
        self.failures += 1
        if self.failures == 1:
            self.deadline = started + batch.sync_retry_window_seconds
            self.delay = max(0.2, batch.sync_retry_backoff_start_seconds)
        else:
            self.delay = min(
                self.delay * 2,
                max(self.delay, batch.sync_retry_backoff_max_seconds),
            )
        if failure.permanent or now + self.delay > self.deadline:
            self.retry_at = now + _FAILURE_COOLDOWN_SECONDS
            return False
        self.retry_at = now + self.delay
        return True
