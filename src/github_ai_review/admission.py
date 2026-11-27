"""Controller deadline accounting for provider admission waits (not network I/O)."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time


class AdmissionCancelled(RuntimeError):
    retryable = False


class AttemptClock:
    def __init__(self):
        self._lock = threading.Lock()
        self._depth = 0
        self._since = 0.0
        self._excluded = 0.0
        self.cancelled = threading.Event()

    def pause(self):
        with self._lock:
            if not self._depth:
                self._since = time.monotonic()
            self._depth += 1

    def resume(self):
        with self._lock:
            self._depth -= 1
            if not self._depth:
                self._excluded += time.monotonic() - self._since

    def deadline(self, original: float | None) -> float | None:
        if original is None:
            return None
        with self._lock:
            # Nested fan-outs exclude the UNION of descendant admission waits,
            # never their sum. Network time remains subject to SDK timeouts.
            if self._depth:
                return None
            return original + self._excluded


ATTEMPT_CLOCKS: ContextVar[tuple[AttemptClock, ...]] = ContextVar("admission_clocks", default=())


def check_cancelled():
    if any(clock.cancelled.is_set() for clock in ATTEMPT_CLOCKS.get()):
        raise AdmissionCancelled("Controller abandoned this attempt before HTTP dispatch")


@contextmanager
def admission_wait():
    clocks = ATTEMPT_CLOCKS.get()
    for clock in clocks:
        clock.pause()
    try:
        check_cancelled()
        yield
    finally:
        for clock in reversed(clocks):
            clock.resume()
