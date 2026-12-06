"""Polymarket fee schedule modeling and net expected-value (Net EV) calculations."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

_ZERO = Decimal("0")
_ONE = Decimal("1")


@dataclass(frozen=True)
class FeeSchedule:
    """Fee parameters extracted from Gamma market metadata."""

    fees_enabled: bool = False
    fee_type: str = ""
    rate: Decimal = Decimal("0")
    exponent: int = 1
    taker_only: bool = True
    rebate_rate: Decimal = Decimal("0")

    @classmethod
    def from_gamma_market(cls, market: dict) -> FeeSchedule:
        enabled = bool(market.get("feesEnabled", False))
        raw_sched = market.get("feeSchedule") or {}
        if not enabled or not isinstance(raw_sched, dict):
            return cls(fees_enabled=False)
        raw_exp = raw_sched.get("exponent")
        exponent = 1 if raw_exp is None or raw_exp == "" else int(raw_exp)
        return cls(
            fees_enabled=True,
            fee_type=str(market.get("feeType") or ""),
            rate=Decimal(str(raw_sched.get("rate", "0") or "0")),
            exponent=exponent,
            taker_only=bool(raw_sched.get("takerOnly", True)),
            rebate_rate=Decimal(str(raw_sched.get("rebateRate", "0") or "0")),
        )

    def fee_per_share(self, price: Decimal, *, is_maker: bool) -> Decimal:
        """Compute USDC fee per share at given fill price."""
        if not self.fees_enabled or self.rate <= _ZERO:
            return _ZERO
        if is_maker and self.taker_only:
            return _ZERO
        if price <= _ZERO or price >= _ONE:
            return _ZERO
        variance = (price * (_ONE - price)) ** self.exponent
        return self.rate * variance

    def total_fee_usdc(self, shares: Decimal, price: Decimal, *, is_maker: bool) -> Decimal:
        return shares * self.fee_per_share(price, is_maker=is_maker)

    def net_ev_per_usdc(
        self,
        *,
        win_prob: Decimal,
        fill_price: Decimal,
        is_maker: bool,
    ) -> Decimal:
        """Expected net return per 1 USDC risked after Polymarket fees."""
        if fill_price <= _ZERO or fill_price >= _ONE:
            return _ZERO
        fee_share = self.fee_per_share(fill_price, is_maker=is_maker)
        effective_cost_per_share = fill_price + fee_share
        expected_payout_per_share = win_prob * _ONE
        return (expected_payout_per_share - effective_cost_per_share) / effective_cost_per_share
