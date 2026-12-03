"""Rolling duty-cycle sustain timer replacing fragile reset-on-blink counters."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class TimerSample:
    ts: float
    passed: bool


@dataclass(frozen=True)
class TimerSnapshot:
    key: str
    status: str  # IDLE | TIMING | TRIGGERED
    elapsed_seconds: float
    target_seconds: int
    duty_cycle: float
    last_passed: bool


class RollingDutyCycleTimer:
    """Tracks whether conditions hold for >= duty_cycle_ratio over sustain_seconds."""

    def __init__(self) -> None:
        self._samples: dict[str, deque[TimerSample]] = {}
        self._first_pass_ts: dict[str, float] = {}

    def record(
        self,
        key: str,
        *,
        now_ts: float,
        passed: bool,
        sustain_seconds: int,
        required_ratio: Decimal,
    ) -> TimerSnapshot:
        if sustain_seconds <= 0:
            return TimerSnapshot(
                key=key,
                status="TRIGGERED" if passed else "IDLE",
                elapsed_seconds=0.0,
                target_seconds=0,
                duty_cycle=1.0 if passed else 0.0,
                last_passed=passed,
            )

        q = self._samples.setdefault(key, deque())
        q.append(TimerSample(ts=now_ts, passed=passed))

        cutoff = now_ts - float(sustain_seconds)
        while q and q[0].ts < cutoff:
            q.popleft()

        if passed and key not in self._first_pass_ts:
            self._first_pass_ts[key] = now_ts

        # Reset anchor if there have been no recent passing samples or pass ratio collapses
        pass_count = sum(1 for s in q if s.passed)
        ratio = (pass_count / len(q)) if q else 0.0
        if not passed and ratio < float(required_ratio) * 0.5:
            self._first_pass_ts.pop(key, None)
            return TimerSnapshot(
                key=key,
                status="IDLE",
                elapsed_seconds=0.0,
                target_seconds=sustain_seconds,
                duty_cycle=ratio,
                last_passed=False,
            )

        first_ts = self._first_pass_ts.get(key)
        if first_ts is None:
            return TimerSnapshot(
                key=key,
                status="IDLE",
                elapsed_seconds=0.0,
                target_seconds=sustain_seconds,
                duty_cycle=ratio,
                last_passed=passed,
            )

        elapsed = max(0.0, now_ts - first_ts)
        triggered = (
            passed
            and elapsed >= float(sustain_seconds)
            and Decimal(str(ratio)) >= required_ratio
        )
        return TimerSnapshot(
            key=key,
            status="TRIGGERED" if triggered else "TIMING",
            elapsed_seconds=elapsed,
            target_seconds=sustain_seconds,
            duty_cycle=round(ratio, 4),
            last_passed=passed,
        )

    def clear(self, key: str) -> None:
        self._samples.pop(key, None)
        self._first_pass_ts.pop(key, None)

    def prune_stale(self, now_ts: float, max_idle_seconds: float = 3600.0) -> None:
        stale_keys = [
            k
            for k, q in self._samples.items()
            if not q or (now_ts - q[-1].ts) > max_idle_seconds
        ]
        for k in stale_keys:
            self.clear(k)
