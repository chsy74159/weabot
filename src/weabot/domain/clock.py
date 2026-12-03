"""Clock abstraction enabling deterministic replay and testability."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    """Abstract time source injected into domain and engine components."""

    def now_ts(self) -> float: ...

    def now_utc(self) -> datetime: ...


class SystemClock:
    """Production wall-clock implementation."""

    def now_ts(self) -> float:
        return time.time()

    def now_utc(self) -> datetime:
        return datetime.now(tz=timezone.utc)


class VirtualClock:
    """Deterministic controllable clock for replay and unit tests."""

    def __init__(self, initial_ts: float = 0.0):
        self._ts = float(initial_ts)

    def now_ts(self) -> float:
        return self._ts

    def now_utc(self) -> datetime:
        return datetime.fromtimestamp(self._ts, tz=timezone.utc)

    def set_ts(self, ts: float) -> None:
        self._ts = float(ts)

    def advance(self, seconds: float) -> float:
        self._ts += float(seconds)
        return self._ts
