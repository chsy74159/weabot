"""Sustain timers: original Weatherbot 8s-debounce continuous timer + optional RollingDutyCycleTimer."""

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
    status: str  # IDLE | TIMING | TRIGGERED | COOLDOWN
    elapsed_seconds: float
    target_seconds: int
    duty_cycle: float
    last_passed: bool
    started_at: float | None = None
    remaining_seconds: float = 0.0
    cooldown_until: float | None = None


class DebounceSustainTimer:
    """Original Weatherbot continuous sustain timer with 8-second grace period and cooldown tracking."""

    def __init__(self, grace_seconds: float = 8.0) -> None:
        self._grace_seconds = float(grace_seconds)
        self._start_ts: dict[str, float] = {}
        self._unmet_since: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}
        self._token_cooldown_until: dict[str, float] = {}
        self._last_seen_ts: dict[str, float] = {}

    @staticmethod
    def _matches_token(key: str, token_id: str) -> bool:
        return key == token_id or key.endswith(f":{token_id}")

    def set_cooldown(self, key: str, *, now_ts: float, seconds: float) -> None:
        self._start_ts.pop(key, None)
        self._unmet_since.pop(key, None)
        self._cooldown_until[key] = now_ts + float(seconds)
        self._last_seen_ts[key] = now_ts

    def set_token_cooldown(self, token_id: str, *, now_ts: float, seconds: float) -> None:
        """Reset all strategy timers on `token_id` and block re-entry across all strategies."""
        if not token_id:
            return
        for k in [
            k
            for k in (set(self._start_ts) | set(self._unmet_since) | set(self._last_seen_ts))
            if self._matches_token(k, token_id)
        ]:
            self._start_ts.pop(k, None)
            self._unmet_since.pop(k, None)
        exp = now_ts + float(seconds)
        prev = self._token_cooldown_until.get(token_id, 0.0)
        self._token_cooldown_until[token_id] = max(prev, exp)

    def clear_token(self, token_id: str) -> None:
        if not token_id:
            return
        self._token_cooldown_until.pop(token_id, None)
        all_keys = (
            set(self._start_ts)
            | set(self._unmet_since)
            | set(self._cooldown_until)
            | set(self._last_seen_ts)
        )
        for k in [k for k in all_keys if self._matches_token(k, token_id)]:
            self.clear(k)

    def get_cooldown_until(self, key: str, now_ts: float) -> float | None:
        active_until: float | None = None
        cd = self._cooldown_until.get(key)
        if cd is not None:
            if cd > now_ts:
                active_until = cd
            else:
                self._cooldown_until.pop(key, None)

        token_id = key.rsplit(":", 1)[-1] if ":" in key else key
        tok_cd = self._token_cooldown_until.get(token_id)
        if tok_cd is not None:
            if tok_cd > now_ts:
                active_until = max(active_until, tok_cd) if active_until is not None else tok_cd
            else:
                self._token_cooldown_until.pop(token_id, None)
        return active_until

    def record(
        self,
        key: str,
        *,
        now_ts: float,
        passed: bool,
        sustain_seconds: int,
        required_ratio: Decimal = Decimal("0.95"),  # noqa: ARG002
    ) -> TimerSnapshot:
        prev_seen = self._last_seen_ts.get(key)
        if prev_seen is not None and (now_ts - prev_seen) > self._grace_seconds:
            self._start_ts.pop(key, None)
            self._unmet_since.pop(key, None)
        self._last_seen_ts[key] = now_ts

        cd = self.get_cooldown_until(key, now_ts)
        if cd is not None:
            return TimerSnapshot(
                key=key,
                status="COOLDOWN",
                elapsed_seconds=0.0,
                target_seconds=sustain_seconds,
                duty_cycle=0.0,
                last_passed=passed,
                started_at=None,
                remaining_seconds=max(0.0, cd - now_ts),
                cooldown_until=cd,
            )

        if sustain_seconds <= 0:
            if passed:
                return TimerSnapshot(
                    key=key,
                    status="TRIGGERED",
                    elapsed_seconds=0.0,
                    target_seconds=0,
                    duty_cycle=1.0,
                    last_passed=True,
                    started_at=now_ts,
                    remaining_seconds=0.0,
                )
            self._start_ts.pop(key, None)
            self._unmet_since.pop(key, None)
            return TimerSnapshot(
                key=key,
                status="IDLE",
                elapsed_seconds=0.0,
                target_seconds=0,
                duty_cycle=0.0,
                last_passed=False,
            )

        if passed:
            self._unmet_since.pop(key, None)
            start = self._start_ts.setdefault(key, now_ts)
            elapsed = max(0.0, now_ts - start)
            remaining = max(0.0, float(sustain_seconds) - elapsed)
            status = "TRIGGERED" if elapsed >= float(sustain_seconds) else "TIMING"
            return TimerSnapshot(
                key=key,
                status=status,
                elapsed_seconds=elapsed,
                target_seconds=sustain_seconds,
                duty_cycle=1.0,
                last_passed=True,
                started_at=start,
                remaining_seconds=remaining,
            )

        # Conditions momentarily unmet: apply 8s debounce grace if already TIMING
        start = self._start_ts.get(key)
        if start is not None:
            unmet_start = self._unmet_since.setdefault(key, now_ts)
            unmet_duration = now_ts - unmet_start
            if unmet_duration < self._grace_seconds:
                elapsed = max(0.0, now_ts - start)
                remaining = max(0.0, float(sustain_seconds) - elapsed)
                return TimerSnapshot(
                    key=key,
                    status="TIMING",
                    elapsed_seconds=elapsed,
                    target_seconds=sustain_seconds,
                    duty_cycle=1.0,
                    last_passed=False,
                    started_at=start,
                    remaining_seconds=remaining,
                )
            self._start_ts.pop(key, None)
            self._unmet_since.pop(key, None)

        return TimerSnapshot(
            key=key,
            status="IDLE",
            elapsed_seconds=0.0,
            target_seconds=sustain_seconds,
            duty_cycle=0.0,
            last_passed=False,
        )

    def clear(self, key: str) -> None:
        self._start_ts.pop(key, None)
        self._unmet_since.pop(key, None)
        self._cooldown_until.pop(key, None)
        self._last_seen_ts.pop(key, None)

    def prune_stale(self, now_ts: float, max_idle_seconds: float = 3600.0) -> None:
        expired_cd = [k for k, cd in self._cooldown_until.items() if cd <= now_ts]
        for k in expired_cd:
            self._cooldown_until.pop(k, None)
        expired_tok_cd = [t for t, cd in self._token_cooldown_until.items() if cd <= now_ts]
        for t in expired_tok_cd:
            self._token_cooldown_until.pop(t, None)
        stale = [k for k, ts in self._last_seen_ts.items() if (now_ts - ts) > max_idle_seconds]
        for k in stale:
            if k not in self._cooldown_until:
                self.clear(k)
            else:
                self._start_ts.pop(k, None)
                self._unmet_since.pop(k, None)
                self._last_seen_ts.pop(k, None)


class RollingDutyCycleTimer:
    """Optional Weabot 2.0 rolling duty-cycle timer (tracks pass ratio over sustain_seconds)."""

    def __init__(self) -> None:
        self._samples: dict[str, deque[TimerSample]] = {}
        self._first_pass_ts: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}
        self._token_cooldown_until: dict[str, float] = {}
        self._last_seen_ts: dict[str, float] = {}

    @staticmethod
    def _matches_token(key: str, token_id: str) -> bool:
        return key == token_id or key.endswith(f":{token_id}")

    def set_cooldown(self, key: str, *, now_ts: float, seconds: float) -> None:
        self.clear(key)
        self._cooldown_until[key] = now_ts + float(seconds)
        self._last_seen_ts[key] = now_ts

    def set_token_cooldown(self, token_id: str, *, now_ts: float, seconds: float) -> None:
        """Reset all strategy timers on `token_id` and block re-entry across all strategies."""
        if not token_id:
            return
        for k in [
            k
            for k in (set(self._samples) | set(self._first_pass_ts) | set(self._last_seen_ts))
            if self._matches_token(k, token_id)
        ]:
            self._samples.pop(k, None)
            self._first_pass_ts.pop(k, None)
        exp = now_ts + float(seconds)
        prev = self._token_cooldown_until.get(token_id, 0.0)
        self._token_cooldown_until[token_id] = max(prev, exp)

    def clear_token(self, token_id: str) -> None:
        if not token_id:
            return
        self._token_cooldown_until.pop(token_id, None)
        all_keys = (
            set(self._samples)
            | set(self._first_pass_ts)
            | set(self._cooldown_until)
            | set(self._last_seen_ts)
        )
        for k in [k for k in all_keys if self._matches_token(k, token_id)]:
            self.clear(k)

    def get_cooldown_until(self, key: str, now_ts: float) -> float | None:
        active_until: float | None = None
        cd = self._cooldown_until.get(key)
        if cd is not None:
            if cd > now_ts:
                active_until = cd
            else:
                self._cooldown_until.pop(key, None)

        token_id = key.rsplit(":", 1)[-1] if ":" in key else key
        tok_cd = self._token_cooldown_until.get(token_id)
        if tok_cd is not None:
            if tok_cd > now_ts:
                active_until = max(active_until, tok_cd) if active_until is not None else tok_cd
            else:
                self._token_cooldown_until.pop(token_id, None)
        return active_until

    def record(
        self,
        key: str,
        *,
        now_ts: float,
        passed: bool,
        sustain_seconds: int,
        required_ratio: Decimal,
    ) -> TimerSnapshot:
        prev_seen = self._last_seen_ts.get(key)
        allowed_gap = max(15.0, float(sustain_seconds) * (1.0 - float(required_ratio)))
        if prev_seen is not None and (now_ts - prev_seen) > allowed_gap:
            self._first_pass_ts.pop(key, None)
            self._samples.pop(key, None)
        self._last_seen_ts[key] = now_ts

        cd = self.get_cooldown_until(key, now_ts)
        if cd is not None:
            return TimerSnapshot(
                key=key,
                status="COOLDOWN",
                elapsed_seconds=0.0,
                target_seconds=sustain_seconds,
                duty_cycle=0.0,
                last_passed=passed,
                remaining_seconds=max(0.0, cd - now_ts),
                cooldown_until=cd,
            )

        if sustain_seconds <= 0:
            return TimerSnapshot(
                key=key,
                status="TRIGGERED" if passed else "IDLE",
                elapsed_seconds=0.0,
                target_seconds=0,
                duty_cycle=1.0 if passed else 0.0,
                last_passed=passed,
                started_at=now_ts if passed else None,
            )

        q = self._samples.setdefault(key, deque())
        cutoff = now_ts - float(sustain_seconds)
        while q and q[0].ts < cutoff:
            q.popleft()
        if not q:
            self._first_pass_ts.pop(key, None)

        q.append(TimerSample(ts=now_ts, passed=passed))

        if passed and key not in self._first_pass_ts:
            self._first_pass_ts[key] = now_ts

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
        remaining = max(0.0, float(sustain_seconds) - elapsed)
        triggered = (
            passed
            and len(q) >= 2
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
            started_at=first_ts,
            remaining_seconds=remaining,
        )

    def clear(self, key: str) -> None:
        self._samples.pop(key, None)
        self._first_pass_ts.pop(key, None)
        self._cooldown_until.pop(key, None)
        self._last_seen_ts.pop(key, None)

    def prune_stale(self, now_ts: float, max_idle_seconds: float = 3600.0) -> None:
        expired_cd = [k for k, cd in self._cooldown_until.items() if cd <= now_ts]
        for k in expired_cd:
            self._cooldown_until.pop(k, None)
        expired_tok_cd = [t for t, cd in self._token_cooldown_until.items() if cd <= now_ts]
        for t in expired_tok_cd:
            self._token_cooldown_until.pop(t, None)

        stale_keys = [
            k
            for k in set(self._samples.keys()) | set(self._last_seen_ts.keys())
            if (k in self._last_seen_ts and (now_ts - self._last_seen_ts[k]) > max_idle_seconds)
            or (
                k in self._samples
                and (not self._samples[k] or (now_ts - self._samples[k][-1].ts) > max_idle_seconds)
            )
        ]
        for k in stale_keys:
            if k not in self._cooldown_until:
                self.clear(k)
            else:
                self._samples.pop(k, None)
                self._first_pass_ts.pop(k, None)
                self._last_seen_ts.pop(k, None)
