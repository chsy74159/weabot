"""Pure Live Order Management System (OMS) with ExecutionGateway, Pre-Flight WAL, and reconciler."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from ..adapters.polymarket_clob import ClobSubmitResult, OrderSigner, PolymarketClobAdapter
from ..domain.clock import Clock
from ..domain.fees import FeeSchedule
from ..domain.orders import OrderIntent, compute_gtd_chain_expiration
from ..persistence.ledger import AsyncLedger
from .risk_gate import RiskDecision

logger = logging.getLogger("OMS")
_ZERO = Decimal("0")


@dataclass(frozen=True)
class ExecutionOutcome:
    accepted: bool
    order_id: str | None
    state: str
    message: str


class ExecutionGateway(Protocol):
    """Abstract order execution gateway (LiveClobGateway in production; SimulatedBookGateway in replay/tests)."""

    @property
    def is_ready(self) -> bool: ...

    def prepare_order(
        self, intent: OrderIntent, *, chain_expiration_ts: int
    ) -> tuple[Any, str]: ...

    async def submit_order(
        self,
        prepared: Any,
        order_hash: str,
        *,
        intent: OrderIntent,
        is_limit: bool,
    ) -> ClobSubmitResult: ...

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None: ...

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool: ...

    async def cancel_all(self) -> bool: ...


class LiveClobGateway:
    """Production Polymarket CLOB execution gateway using isolated EIP-712 OrderSigner."""

    def __init__(self, *, signer: OrderSigner, clob: PolymarketClobAdapter):
        self._signer = signer
        self._clob = clob

    @property
    def is_ready(self) -> bool:
        return self._signer.is_ready

    def prepare_order(
        self, intent: OrderIntent, *, chain_expiration_ts: int
    ) -> tuple[dict[str, Any], str]:
        return self._signer.build_and_sign_order(
            intent,
            chain_expiration_ts=chain_expiration_ts,
        )

    async def submit_order(
        self,
        prepared: Any,
        order_hash: str,
        *,
        intent: OrderIntent,  # noqa: ARG002
        is_limit: bool,
    ) -> ClobSubmitResult:
        return await self._clob.post_signed_order(
            prepared,
            order_hash,
            is_limit=is_limit,
        )

    async def get_order(self, clob_order_id: str) -> dict[str, Any] | None:
        return await self._clob.get_order(clob_order_id)

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        return await self._clob.cancel_orders(clob_order_ids)

    async def cancel_all(self) -> bool:
        return await self._clob.cancel_all()


class OrderManagementSystem:
    """Executes orders through Pre-Flight WAL against live.db and reconciles delayed/open orders."""

    def __init__(
        self,
        *,
        clock: Clock,
        ledger: AsyncLedger,
        gateway: ExecutionGateway,
    ):
        self._clock = clock
        self._ledger = ledger
        self._gateway = gateway

    async def submit_intent(
        self,
        *,
        intent: OrderIntent,
        risk: RiskDecision,
        allow_multi_same_side: bool,
        fee_schedule: FeeSchedule | None = None,
        wallet_cash_usdc: Decimal | None = None,
    ) -> ExecutionOutcome:
        if not risk.approved or risk.adjusted_intent is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", risk.reason)

        if not self._gateway.is_ready:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "Live signer not configured")

        eff_intent = risk.adjusted_intent
        if eff_intent.side == "BUY" and wallet_cash_usdc is None:
            return ExecutionOutcome(
                False, None, "REJECTED_RISK", "Live wallet balance unavailable (Fail-Closed)"
            )

        now_ts = self._clock.now_ts()
        is_limit = eff_intent.order_kind in ("LIMIT_GTC", "LIMIT_GTD")
        chain_exp = (
            compute_gtd_chain_expiration(now_ts, eff_intent.local_timeout_seconds)
            if eff_intent.order_kind == "LIMIT_GTD"
            else 0
        )
        local_deadline = (
            now_ts + float(eff_intent.local_timeout_seconds)
            if is_limit and eff_intent.local_timeout_seconds > 0
            else 0.0
        )

        prepared, order_hash = self._gateway.prepare_order(
            eff_intent,
            chain_expiration_ts=chain_exp,
        )

        reserve = await self._ledger.reserve_and_create_intent(
            intent=eff_intent,
            order_hash=order_hash,
            chain_expiration_ts=chain_exp,
            local_deadline_ts=local_deadline,
            city_daily_cap=risk.city_daily_cap,
            target_cap=risk.target_cap,
            allow_multi_strategy_same_side=allow_multi_same_side,
            wallet_cash_usdc=wallet_cash_usdc,
            now_ts=now_ts,
        )
        if not reserve.accepted or reserve.order_id is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", reserve.reason)

        order_id = reserve.order_id
        res = await self._gateway.submit_order(
            prepared,
            order_hash,
            intent=eff_intent,
            is_limit=is_limit,
        )
        if res.mapped_state == "FILLED":
            sh = res.filled_shares if res.filled_shares > _ZERO else eff_intent.shares
            px = res.avg_fill_price if res.avg_fill_price > _ZERO else eff_intent.limit_price
            fee = (fee_schedule or FeeSchedule()).total_fee_usdc(
                sh, px, is_maker=is_limit and eff_intent.post_only
            )
            await self._ledger.apply_fill(
                order_id=order_id,
                filled_shares=sh,
                fill_price=px,
                fee_usdc=fee,
                is_final=True,
                clob_order_id=res.clob_order_id,
                now_ts=now_ts,
            )
            return ExecutionOutcome(True, order_id, "FILLED", f"Order filled {sh}@{px:.4f}")

        await self._ledger.mark_order_submitted(
            order_id=order_id,
            new_state=res.mapped_state,
            clob_order_id=res.clob_order_id,
            error_msg=res.error_msg,
            now_ts=now_ts,
        )
        accepted = res.mapped_state in ("LIVE_OPEN", "LIVE_DELAYED", "RECONCILING")
        return ExecutionOutcome(
            accepted,
            order_id,
            res.mapped_state,
            res.error_msg or f"Order state={res.mapped_state}",
        )

    async def reconcile_open_orders(self) -> None:
        """Enforce local GTD timeouts and reconcile LIVE_DELAYED / RECONCILING / LIVE_OPEN orders."""
        now_ts = self._clock.now_ts()
        active = await self._ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED")
        )
        for ord_row in active:
            order_id = ord_row["order_id"]
            deadline = float(ord_row["local_deadline_ts"] or 0.0)
            state = ord_row["state"]

            # 1. Local GTD timeout cancellation (keeps chain exp > now+60s while cancelling promptly)
            if deadline > 0 and now_ts >= deadline and state in ("LIVE_OPEN", "PARTIALLY_FILLED"):
                await self.cancel_order(order_id=order_id, reason="Local GTD deadline expired")
                continue

            # 2. CLOB order status reconciliation
            clob_id = ord_row.get("clob_order_id")
            if clob_id:
                remote = await self._gateway.get_order(clob_id)
                if not remote:
                    continue
                r_status = str(remote.get("status") or "").lower()
                if r_status == "matched":
                    matched_sz = Decimal(str(remote.get("size_matched") or ord_row["shares_requested"]))
                    px = Decimal(str(remote.get("price") or ord_row["limit_price"]))
                    await self._ledger.apply_fill(
                        order_id=order_id,
                        filled_shares=matched_sz,
                        fill_price=px,
                        is_final=True,
                        now_ts=now_ts,
                    )
                elif r_status in ("canceled", "cancelled", "expired"):
                    await self._ledger.cancel_order_atomic(
                        order_id=order_id,
                        reason=f"Reconciled remote status={r_status}",
                        now_ts=now_ts,
                    )
                elif r_status == "live" and state != "LIVE_OPEN":
                    await self._ledger.mark_order_submitted(
                        order_id=order_id,
                        new_state="LIVE_OPEN",
                        clob_order_id=clob_id,
                        now_ts=now_ts,
                    )

    async def cancel_order(self, *, order_id: str, reason: str = "User cancelled") -> bool:
        ord_row = await self._ledger.get_order(order_id)
        if ord_row is None:
            return False
        if ord_row.get("clob_order_id"):
            ok = await self._gateway.cancel_orders([ord_row["clob_order_id"]])
            if not ok:
                return False
        return await self._ledger.cancel_order_atomic(
            order_id=order_id, reason=reason, now_ts=self._clock.now_ts()
        )

    async def cancel_all_orders(self) -> int:
        if self._gateway.is_ready:
            await self._gateway.cancel_all()
        open_orders = await self._ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED")
        )
        cancelled = 0
        now_ts = self._clock.now_ts()
        for o in open_orders:
            if await self._ledger.cancel_order_atomic(order_id=o["order_id"], reason="Cancel all", now_ts=now_ts):
                cancelled += 1
        return cancelled
