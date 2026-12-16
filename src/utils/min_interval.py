"""A client-side limit on how often a provider is called (politeness, not retry): at most one
request per ``min_interval`` seconds across all threads of the process, and an honoured
``Retry-After`` (``defer``)."""

from __future__ import annotations

import threading
import time


class MinIntervalLimiter:
    """``wait()`` before each request; ``defer(seconds)`` after a 429 with a ``Retry-After``."""

    def __init__(self, min_interval: float):
        self.min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._next = 0.0  # time.monotonic() of the next allowed request

    def wait(self) -> float:
        """Block until this caller's slot; returns the seconds slept (each caller reserves its
        slot under the lock, then sleeps outside it)."""
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self.min_interval
        pause = slot - now
        if pause > 0:
            time.sleep(pause)
        return max(pause, 0.0)

    def defer(self, seconds: float) -> None:
        """No request before ``seconds`` from now (the provider said so)."""
        with self._lock:
            self._next = max(self._next, time.monotonic() + max(0.0, float(seconds)))
