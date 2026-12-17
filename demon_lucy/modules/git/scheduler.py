"""One short-lived consumer per checkout. No timer or idle polling loop."""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass

from demon_lucy.lib.args.models import ParsedArgs
from demon_lucy.lib.logfmt import log_record
from demon_lucy.lib.operating_system import OperatingSystem

logger = logging.getLogger(__name__)


@dataclass
class Request:
    repo_root: str
    event_type: str
    paths: list[str]
    args: ParsedArgs
    operating_system: OperatingSystem
    event_id: str
    changed_events: int = 1

    def combine(self, newer: Request) -> Request:
        # Paths are hints for commit messages only. git add -A sees every change.
        selected = self if newer.event_type == "opened" else newer
        limit = max(1, selected.args.require("git-commit-message-max-body-files").value)
        paths = dict.fromkeys((*self.paths, *newer.paths))
        selected.paths = list(paths)[:limit]
        selected.changed_events = self.changed_events + newer.changed_events
        return selected


class RepoQueue:
    def __init__(self, resume_at: float = 0.0) -> None:
        self.condition = threading.Condition()
        self.pending: Request | None = None
        self.resume_at = resume_at

    def put(self, request: Request) -> None:
        with self.condition:
            self.pending = self.pending.combine(request) if self.pending else request
            self.condition.notify()

    def take(self, wait: float = 0.0) -> Request | None:
        with self.condition:
            if wait > 0:
                self.condition.wait_for(lambda: self.pending is not None, timeout=wait)
            request, self.pending = self.pending, None
            return request

    def during_push(
        self,
        send: Callable[[], subprocess.CompletedProcess[str]],
        save: Callable[[Request], bool],
    ) -> subprocess.CompletedProcess[str]:
        """Only the read-only network step can overlap local commits.

        The consumer owns Lucy's repository lock throughout. It handles saves
        immediately and always joins the sender before merge or lock release.
        """
        result: Future[subprocess.CompletedProcess[str]] = Future()

        def transmit() -> None:
            try:
                result.set_result(send())
            except BaseException as exc:
                result.set_exception(exc)
            finally:
                with self.condition:
                    self.condition.notify()

        sender = threading.Thread(target=transmit, name="lucy-git-push", daemon=True)
        sender.start()
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(
                        lambda: result.done() or self.pending is not None
                    )
                    if result.done():
                        break
                    request = self.take()
                if request is not None and not save(request):
                    break
        finally:
            sender.join()
        return result.result()


class Scheduler:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._active: dict[str, RepoQueue] = {}
        self._cooldowns: dict[str, float] = {}

    def submit(self, request: Request, run: Callable[[RepoQueue], None]) -> None:
        root = request.repo_root
        with self._guard:
            current = self._active.get(root)
            if current is not None:
                current.put(request)
                return
            if self._cooldowns:
                now = time.monotonic()
                self._cooldowns = {
                    path: until
                    for path, until in self._cooldowns.items()
                    if until > now
                }
            queue = RepoQueue(self._cooldowns.pop(root, 0.0))
            queue.put(request)
            self._active[root] = queue
            thread = threading.Thread(
                target=self._consume,
                args=(root, queue, run),
                name="lucy-git",
                daemon=True,
            )
            try:
                thread.start()
            except RuntimeError:
                del self._active[root]
                raise

    def _consume(
        self, root: str, queue: RepoQueue, run: Callable[[RepoQueue], None]
    ) -> None:
        while True:
            try:
                run(queue)
            except Exception:
                logger.exception(
                    log_record("git.sync_failed", repo=root, reason="unexpected")
                )
            # Atomically hand a late arrival back to this consumer or retire it.
            with self._guard:
                if queue.pending is not None:
                    continue
                del self._active[root]
                if queue.resume_at > time.monotonic():
                    self._cooldowns[root] = queue.resume_at
                return
