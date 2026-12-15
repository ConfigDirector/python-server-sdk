from __future__ import annotations

import threading
from typing import Protocol

__all__ = ["SYSTEM_CLOCK", "Clock"]


class Clock(Protocol):
    def stopped_within(self, stop: threading.Event, seconds: float) -> bool: ...


class _SystemClock:
    def stopped_within(self, stop: threading.Event, seconds: float) -> bool:
        return stop.wait(seconds)


SYSTEM_CLOCK: Clock = _SystemClock()
