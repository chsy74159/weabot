"""Pure Live Order Management System (OMS) with Pre-Flight WAL, orphan recovery, and partial-fill preservation."""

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

    async def get_open_orders(self) -> list[dict[str, Any]] | None: ...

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

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return await self._clob.get_open_orders()

    async def cancel_orders(self, clob_order_ids: list[str]) -> bool:
        return await self._clob.cancel_orders(clob_order_ids)

    async def cancel_all(self) -> bool:
        return await self._clob.cancel_all()


class OrderManagementSystem:
    """Executes orders through Pre-Flight WAL against live.db and reconciles delayed/open/orphan orders."""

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
            return ExecutionOutcome(False, None, "REJECTED_RISK", "未配置实盘私钥签名器")

        eff_intent = risk.adjusted_intent
        if eff_intent.side == "BUY" and wallet_cash_usdc is None:
            return ExecutionOutcome(
                False, None, "REJECTED_RISK", "实盘钱包余额查询失败 (Fail-Closed)"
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

        try:
            prepared, order_hash = self._gateway.prepare_order(
                eff_intent,
                chain_expiration_ts=chain_exp,
            )
        except ValueError as exc:
            return ExecutionOutcome(False, None, "REJECTED_RISK", str(exc))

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
            return ExecutionOutcome(True, order_id, "FILLED", f"已成交 {sh}@{px:.4f}")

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
            res.error_msg or f"订单状态={res.mapped_state}",
        )

    async def reconcile_open_orders(
        self,
        *,
        fee_map: dict[str, FeeSchedule] | None = None,
        skip_local_deadline_cancel: bool = False,
    ) -> None:
        """Enforce local GTD timeouts, recover orphan RECONCILING orders, and sync partial/full fills."""
        now_ts = self._clock.now_ts()
        active = await self._ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED")
        )
        if not active:
            return

        # Fetch open orders once if any order is missing clob_order_id (orphan recovery)
        has_orphans = any(not o.get("clob_order_id") for o in active)
        remote_open_list: list[dict[str, Any]] | None = None
        if has_orphans and self._gateway.is_ready:
            remote_open_list = await self._gateway.get_open_orders()

        for ord_row in active:
            order_id = ord_row["order_id"]
            deadline = float(ord_row["local_deadline_ts"] or 0.0)
            state = ord_row["state"]
            is_maker = bool(ord_row.get("post_only"))
            fs = (fee_map or {}).get(ord_row["market_id"], FeeSchedule())

            # 1. Local GTD timeout cancellation (unless coordinator handles reprice_policy directly)
            if (
                not skip_local_deadline_cancel
                and deadline > 0
                and now_ts >= deadline
                and state in ("LIVE_OPEN", "PARTIALLY_FILLED")
            ):
                await self.cancel_order(
                    order_id=order_id, reason="本地 GTD 挂单超时撤单", fee_schedule=fs
                )
                continue

            # 2. Recover orphaned RECONCILING / SIGNED_PENDING orders lacking clob_order_id
            clob_id = ord_row.get("clob_order_id")
            if not clob_id:
                created_ts = float(ord_row.get("created_ts") or now_ts)
                age = now_ts - created_ts
                if remote_open_list is not None:
                    matched_remote = self._match_orphan_order(ord_row, remote_open_list)
                    if matched_remote is not None:
                        found_id = str(matched_remote.get("id") or matched_remote.get("orderID") or "")
                        if found_id:
                            await self._ledger.mark_order_submitted(
                                order_id=order_id,
                                new_state="LIVE_OPEN",
                                clob_order_id=found_id,
                                now_ts=now_ts,
                            )
                            continue
                    # Confirmed absent from CLOB open orders after 90s -> safely release lock
                    if age >= 90.0:
                        await self._ledger.cancel_order_atomic(
                            order_id=order_id,
                            reason="孤儿 RECONCILING 订单对账确认未上链，已安全释放冻结资金",
                            now_ts=now_ts,
                        )
                continue

            # 3. CLOB order status reconciliation
            remote = await self._gateway.get_order(clob_id)
            if not remote:
                continue
            r_status = str(remote.get("status") or "").lower()
            matched_sz = Decimal(str(remote.get("size_matched") or "0"))
            prev_filled = Decimal(str(ord_row.get("shares_filled") or "0"))
            px = Decimal(str(remote.get("price") or ord_row["limit_price"]))

            if r_status in ("matched", "filled"):
                final_sz = matched_sz if matched_sz > _ZERO else Decimal(str(ord_row["shares_requested"]))
                delta_sz = max(_ZERO, final_sz - prev_filled)
                fee = fs.total_fee_usdc(delta_sz, px, is_maker=is_maker) if delta_sz > _ZERO else _ZERO
                await self._ledger.apply_fill(
                    order_id=order_id,
                    filled_shares=delta_sz if delta_sz > _ZERO else final_sz,
                    fill_price=px,
                    fee_usdc=fee,
                    is_final=True,
                    now_ts=now_ts,
                )
            elif r_status in ("canceled", "cancelled", "expired", "invalid"):
                # Preserve partial fills instead of discarding filled position!
                if matched_sz > prev_filled:
                    delta_sz = matched_sz - prev_filled
                    fee = fs.total_fee_usdc(delta_sz, px, is_maker=is_maker)
                    await self._ledger.apply_fill(
                        order_id=order_id,
                        filled_shares=delta_sz,
                        fill_price=px,
                        fee_usdc=fee,
                        is_final=True,
                        now_ts=now_ts,
                    )
                elif prev_filled > _ZERO:
                    await self._ledger.apply_fill(
                        order_id=order_id,
                        filled_shares=_ZERO,
                        fill_price=px,
                        fee_usdc=_ZERO,
                        is_final=True,
                        now_ts=now_ts,
                    )
                else:
                    await self._ledger.cancel_order_atomic(
                        order_id=order_id,
                        reason=f"CLOB 远端状态同步={r_status}",
                        now_ts=now_ts,
                    )
            elif r_status == "live":
                if matched_sz > prev_filled:
                    delta_sz = matched_sz - prev_filled
                    fee = fs.total_fee_usdc(delta_sz, px, is_maker=is_maker)
                    await self._ledger.apply_fill(
                        order_id=order_id,
                        filled_shares=delta_sz,
                        fill_price=px,
                        fee_usdc=fee,
                        is_final=False,
                        now_ts=now_ts,
                    )
                elif state != "LIVE_OPEN":
                    await self._ledger.mark_order_submitted(
                        order_id=order_id,
                        new_state="LIVE_OPEN",
                        clob_order_id=clob_id,
                        now_ts=now_ts,
                    )

    @staticmethod
    def _match_orphan_order(
        ord_row: dict[str, Any], remote_open_list: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        oh = str(ord_row.get("order_hash") or "").lower()
        tok = str(ord_row.get("token_id") or "")
        side = str(ord_row.get("side") or "").upper()
        for r in remote_open_list:
            rid = str(r.get("id") or r.get("orderID") or "").lower()
            if oh and rid and rid == oh:
                return r
            r_tok = str(r.get("asset_id") or r.get("token_id") or "")
            r_side = str(r.get("side") or "").upper()
            if r_tok == tok and r_side == side:
                try:
                    if Decimal(str(r.get("price") or "0")) == Decimal(str(ord_row["limit_price"])):
                        return r
                except Exception:
                    pass
        return None

    async def cancel_order(
        self,
        *,
        order_id: str,
        reason: str = "用户手动撤单",
        fee_schedule: FeeSchedule | None = None,
    ) -> bool:
        ord_row = await self._ledger.get_order(order_id)
        if ord_row is None:
            return False
        now_ts = self._clock.now_ts()
        clob_id = ord_row.get("clob_order_id")
        if clob_id:
            # Capture last-second partial/full match before cancelling
            remote = await self._gateway.get_order(clob_id)
            if remote:
                matched_sz = Decimal(str(remote.get("size_matched") or "0"))
                prev_filled = Decimal(str(ord_row.get("shares_filled") or "0"))
                r_status = str(remote.get("status") or "").lower()
                if r_status in ("matched", "filled") or matched_sz > prev_filled:
                    px = Decimal(str(remote.get("price") or ord_row["limit_price"]))
                    delta = max(_ZERO, matched_sz - prev_filled)
                    fs = fee_schedule or FeeSchedule()
                    fee = fs.total_fee_usdc(delta, px, is_maker=bool(ord_row.get("post_only")))
                    if r_status in ("matched", "filled"):
                        await self._ledger.apply_fill(
                            order_id=order_id,
                            filled_shares=delta if delta > _ZERO else matched_sz,
                            fill_price=px,
                            fee_usdc=fee,
                            is_final=True,
                            now_ts=now_ts,
                        )
                        return True
                    # Cancel remaining on CLOB then finalize partial fill
                    await self._gateway.cancel_orders([clob_id])
                    await self._ledger.apply_fill(
                        order_id=order_id,
                        filled_shares=delta,
                        fill_price=px,
                        fee_usdc=fee,
                        is_final=True,
                        now_ts=now_ts,
                    )
                    return True

            ok = await self._gateway.cancel_orders([clob_id])
            if not ok:
                return False

        # Preserve any previously recorded partial fills on cancel
        prev_filled = Decimal(str(ord_row.get("shares_filled") or "0"))
        if prev_filled > _ZERO:
            px = Decimal(str(ord_row.get("avg_fill_price") or ord_row["limit_price"]))
            await self._ledger.apply_fill(
                order_id=order_id,
                filled_shares=_ZERO,
                fill_price=px,
                fee_usdc=_ZERO,
                is_final=True,
                now_ts=now_ts,
            )
            return True

        return await self._ledger.cancel_order_atomic(
            order_id=order_id, reason=reason, now_ts=now_ts
        )

    async def cancel_all_orders(self) -> int:
        open_orders = await self._ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED")
        )
        if self._gateway.is_ready:
            await self._gateway.cancel_all()
        cancelled = 0
        now_ts = self._clock.now_ts()
        for o in open_orders:
            ok = await self._ledger.cancel_order_atomic(
                order_id=o["order_id"], reason="一键全部撤单", now_ts=now_ts
            )
            if ok:
                cancelled += 1
        return cancelled
