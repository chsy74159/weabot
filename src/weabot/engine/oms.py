"""Pure Live Order Management System (OMS) with Pre-Flight WAL, orphan recovery, and partial-fill preservation."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

from ..adapters.polymarket_clob import ClobSubmitResult, OrderSigner, PolymarketClobAdapter
from ..domain.clock import Clock
from ..domain.fees import FeeSchedule
from ..domain.orders import OrderIntent, compute_gtd_chain_expiration
from ..logging_utils import get_log_ring_buffer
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

    async def lookup_order(
        self, order_id_or_hash: str
    ) -> tuple[Literal["FOUND", "NOT_FOUND", "ERROR"], dict[str, Any] | None]:
        return await self._clob.lookup_order(order_id_or_hash)

    async def get_open_orders(self) -> list[dict[str, Any]] | None:
        return await self._clob.get_open_orders()

    async def get_trades(self) -> list[dict[str, Any]] | None:
        return await self._clob.get_trades()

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
        self._orphan_alert_last_ts: dict[str, float] = {}
        self.last_cancel_all_remote_ok: bool = True

    async def _lookup_order(
        self, order_id_or_hash: str
    ) -> tuple[str, dict[str, Any] | None]:
        lookup_fn = getattr(self._gateway, "lookup_order", None)
        if callable(lookup_fn):
            return await lookup_fn(order_id_or_hash)
        remote = await self._gateway.get_order(order_id_or_hash)
        if isinstance(remote, dict):
            return "FOUND", remote
        return "ERROR", None

    async def _get_trades(self) -> list[dict[str, Any]] | None:
        trades_fn = getattr(self._gateway, "get_trades", None)
        if callable(trades_fn):
            return await trades_fn()
        return None

    async def submit_intent(
        self,
        *,
        intent: OrderIntent,
        risk: RiskDecision,
        allow_multi_same_side: bool,
        allow_existing_position_topup: bool = False,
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
            allow_existing_position_topup=allow_existing_position_topup,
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
            await self._ledger.apply_fill(
                order_id=order_id,
                cumulative_filled_shares=sh,
                fill_price=px,
                fee_schedule=fee_schedule or FeeSchedule(),
                is_maker=is_limit and eff_intent.post_only,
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

        # Fetch open orders & recent trades once if any order is missing clob_order_id (orphan recovery)
        has_orphans = any(not o.get("clob_order_id") for o in active)
        remote_open_list: list[dict[str, Any]] | None = None
        remote_trades: list[dict[str, Any]] | None = None
        if has_orphans and self._gateway.is_ready:
            remote_open_list = await self._gateway.get_open_orders()
            remote_trades = await self._get_trades()

        claimed_clob_ids: set[str] = {
            str(o["clob_order_id"]).lower()
            for o in active
            if o.get("clob_order_id")
        }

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
                # Avoid racing an in-flight submit_order() HTTP call for fresh SIGNED_PENDING rows
                if state == "SIGNED_PENDING" and age < 15.0:
                    continue

                if remote_open_list is not None:
                    matched_remote = self._match_orphan_order(
                        ord_row, remote_open_list, exclude_ids=claimed_clob_ids
                    )
                    if matched_remote is not None:
                        found_id = str(matched_remote.get("id") or matched_remote.get("orderID") or "")
                        if found_id:
                            claimed_clob_ids.add(found_id.lower())
                            await self._ledger.mark_order_submitted(
                                order_id=order_id,
                                new_state="LIVE_OPEN",
                                clob_order_id=found_id,
                                now_ts=now_ts,
                            )
                            continue

                # Secondary check 1: query CLOB directly by deterministic EIP-712 order_hash
                order_hash = str(ord_row.get("order_hash") or "").strip()
                lookup_state = "ERROR"
                remote_by_hash: dict[str, Any] | None = None
                if order_hash and self._gateway.is_ready:
                    lookup_state, remote_by_hash = await self._lookup_order(order_hash)
                    if lookup_state == "FOUND" and remote_by_hash is not None:
                        found_id = str(
                            remote_by_hash.get("id") or remote_by_hash.get("orderID") or order_hash
                        )
                        claimed_clob_ids.add(found_id.lower())
                        await self._reconcile_remote_order(
                            ord_row=ord_row,
                            remote=remote_by_hash,
                            clob_id=found_id,
                            fs=fs,
                            is_maker=is_maker,
                            now_ts=now_ts,
                        )
                        continue

                # Secondary check 2: inspect authenticated user trades (/data/trades) for instant fills
                if remote_trades is not None and order_hash:
                    tr_shares, tr_vwap = self._match_orphan_trades(ord_row, remote_trades)
                    if tr_shares > _ZERO:
                        req_sh = Decimal(str(ord_row.get("shares_requested") or "0"))
                        prev_filled = Decimal(str(ord_row.get("shares_filled") or "0"))
                        is_market = ord_row.get("order_kind") in ("MARKET_IOC", "MARKET_FOK")
                        is_final = is_market or (tr_shares >= req_sh and req_sh > _ZERO)
                        await self._ledger.apply_fill(
                            order_id=order_id,
                            cumulative_filled_shares=max(tr_shares, prev_filled),
                            fill_price=tr_vwap,
                            fee_schedule=fs,
                            is_maker=is_maker,
                            is_final=is_final,
                            clob_order_id=order_hash,
                            now_ts=now_ts,
                        )
                        continue

                # Only release reserved funds after 90s when ALL 3 channels definitively confirm absence!
                if age >= 90.0:
                    confirmed_absent = (
                        remote_open_list is not None
                        and lookup_state == "NOT_FOUND"
                        and remote_trades is not None
                    )
                    if confirmed_absent:
                        self._orphan_alert_last_ts.pop(order_id, None)
                        await self._ledger.cancel_order_atomic(
                            order_id=order_id,
                            reason="孤儿 RECONCILING 订单经挂单/详情/成交记录三重核验未上链，已安全释放冻结资金",
                            now_ts=now_ts,
                        )
                    else:
                        # Fail-Closed: never auto-release funds when verification is inconclusive
                        last_alert = self._orphan_alert_last_ts.get(order_id, 0.0)
                        if (now_ts - last_alert) >= 60.0:
                            self._orphan_alert_last_ts[order_id] = now_ts
                            msg = (
                                f"[孤儿单 Fail-Closed 告警] 订单 {order_id} ({ord_row['city']} {ord_row['bucket_label']}) "
                                f"已悬停 {int(age)}s，三重核验未明确排除上链可能 "
                                f"(open_ok={remote_open_list is not None}, lookup={lookup_state}, trades_ok={remote_trades is not None})，"
                                "已冻结资金等待继续对账或人工介入"
                            )
                            logger.error(msg)
                            get_log_ring_buffer().add_event("ERROR", msg, city=ord_row["city"], logger_name="OMS")
                continue

            # 3. CLOB order status reconciliation
            remote = await self._gateway.get_order(clob_id)
            if not remote:
                continue
            await self._reconcile_remote_order(
                ord_row=ord_row,
                remote=remote,
                clob_id=clob_id,
                fs=fs,
                is_maker=is_maker,
                now_ts=now_ts,
            )

    async def _reconcile_remote_order(
        self,
        *,
        ord_row: dict[str, Any],
        remote: dict[str, Any],
        clob_id: str,
        fs: FeeSchedule,
        is_maker: bool,
        now_ts: float,
    ) -> None:
        order_id = ord_row["order_id"]
        state = ord_row["state"]
        r_status = str(remote.get("status") or "").lower()
        matched_sz = Decimal(str(remote.get("size_matched") or "0"))
        prev_filled = Decimal(str(ord_row.get("shares_filled") or "0"))
        px = Decimal(str(remote.get("price") or ord_row["limit_price"]))

        if r_status in ("matched", "filled"):
            final_sz = matched_sz if matched_sz > _ZERO else Decimal(str(ord_row["shares_requested"]))
            await self._ledger.apply_fill(
                order_id=order_id,
                cumulative_filled_shares=max(final_sz, prev_filled),
                fill_price=px,
                fee_schedule=fs,
                is_maker=is_maker,
                is_final=True,
                clob_order_id=clob_id,
                now_ts=now_ts,
            )
        elif r_status in ("canceled", "cancelled", "expired", "invalid"):
            # Preserve partial fills instead of discarding filled position!
            cum_filled = max(matched_sz, prev_filled)
            if cum_filled > _ZERO:
                await self._ledger.apply_fill(
                    order_id=order_id,
                    cumulative_filled_shares=cum_filled,
                    fill_price=px,
                    fee_schedule=fs,
                    is_maker=is_maker,
                    is_final=True,
                    clob_order_id=clob_id,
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
                await self._ledger.apply_fill(
                    order_id=order_id,
                    cumulative_filled_shares=matched_sz,
                    fill_price=px,
                    fee_schedule=fs,
                    is_maker=is_maker,
                    is_final=False,
                    clob_order_id=clob_id,
                    now_ts=now_ts,
                )
            elif state not in ("LIVE_OPEN", "PARTIALLY_FILLED") or not ord_row.get("clob_order_id"):
                target_live: Any = "PARTIALLY_FILLED" if state == "PARTIALLY_FILLED" else "LIVE_OPEN"
                await self._ledger.mark_order_submitted(
                    order_id=order_id,
                    new_state=target_live,
                    clob_order_id=clob_id,
                    now_ts=now_ts,
                )

    @staticmethod
    def _match_orphan_order(
        ord_row: dict[str, Any],
        remote_open_list: list[dict[str, Any]],
        *,
        exclude_ids: set[str] | None = None,
    ) -> dict[str, Any] | None:
        oh = str(ord_row.get("order_hash") or "").lower()
        tok = str(ord_row.get("token_id") or "")
        side = str(ord_row.get("side") or "").upper()
        excluded = exclude_ids or set()
        for r in remote_open_list:
            rid = str(r.get("id") or r.get("orderID") or "").lower()
            if rid and rid in excluded:
                continue
            if oh and rid and rid == oh:
                return r
        for r in remote_open_list:
            rid = str(r.get("id") or r.get("orderID") or "").lower()
            if rid and rid in excluded:
                continue
            r_tok = str(r.get("asset_id") or r.get("token_id") or "")
            r_side = str(r.get("side") or "").upper()
            if r_tok == tok and r_side == side:
                try:
                    if Decimal(str(r.get("price") or "0")) == Decimal(str(ord_row["limit_price"])):
                        return r
                except Exception:
                    pass
        return None

    @staticmethod
    def _match_orphan_trades(
        ord_row: dict[str, Any],
        remote_trades: list[dict[str, Any]],
    ) -> tuple[Decimal, Decimal]:
        oh = str(ord_row.get("order_hash") or "").lower()
        if not oh:
            return _ZERO, _ZERO
        fallback_px = Decimal(str(ord_row.get("limit_price") or "0"))
        total_sh = _ZERO
        total_notional = _ZERO
        for tr in remote_trades:
            taker_id = str(tr.get("taker_order_id") or "").lower()
            if taker_id == oh:
                try:
                    sz = Decimal(str(tr.get("size") or "0"))
                    px = Decimal(str(tr.get("price") or fallback_px))
                    if sz > _ZERO:
                        total_sh += sz
                        total_notional += sz * px
                except Exception:
                    pass
            for mo in tr.get("maker_orders") or []:
                if not isinstance(mo, dict):
                    continue
                mo_id = str(mo.get("order_id") or "").lower()
                if mo_id == oh:
                    try:
                        sz = Decimal(str(mo.get("matched_amount") or mo.get("size") or "0"))
                        px = Decimal(str(mo.get("price") or tr.get("price") or fallback_px))
                        if sz > _ZERO:
                            total_sh += sz
                            total_notional += sz * px
                    except Exception:
                        pass
        if total_sh <= _ZERO:
            return _ZERO, _ZERO
        return total_sh, (total_notional / total_sh)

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
        is_maker = bool(ord_row.get("post_only"))
        fs = fee_schedule or FeeSchedule()
        if clob_id:
            # Capture last-second partial/full match before cancelling
            remote = await self._gateway.get_order(clob_id)
            if remote:
                matched_sz = Decimal(str(remote.get("size_matched") or "0"))
                prev_filled = Decimal(str(ord_row.get("shares_filled") or "0"))
                r_status = str(remote.get("status") or "").lower()
                if r_status in ("matched", "filled") or matched_sz > prev_filled:
                    px = Decimal(str(remote.get("price") or ord_row["limit_price"]))
                    if r_status in ("matched", "filled"):
                        final_sz = matched_sz if matched_sz > _ZERO else Decimal(str(ord_row["shares_requested"]))
                        await self._ledger.apply_fill(
                            order_id=order_id,
                            cumulative_filled_shares=max(final_sz, prev_filled),
                            fill_price=px,
                            fee_schedule=fs,
                            is_maker=is_maker,
                            is_final=True,
                            now_ts=now_ts,
                        )
                        return True
                    # Cancel remaining on CLOB first; ONLY finalize if remote cancel actually succeeded!
                    cancel_ok = await self._gateway.cancel_orders([clob_id])
                    if not cancel_ok:
                        if matched_sz > prev_filled:
                            await self._ledger.apply_fill(
                                order_id=order_id,
                                cumulative_filled_shares=matched_sz,
                                fill_price=px,
                                fee_schedule=fs,
                                is_maker=is_maker,
                                is_final=False,
                                now_ts=now_ts,
                            )
                        return False
                    await self._ledger.apply_fill(
                        order_id=order_id,
                        cumulative_filled_shares=max(matched_sz, prev_filled),
                        fill_price=px,
                        fee_schedule=fs,
                        is_maker=is_maker,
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
                cumulative_filled_shares=prev_filled,
                fill_price=px,
                fee_schedule=fs,
                is_maker=is_maker,
                is_final=True,
                now_ts=now_ts,
            )
            return True

        return await self._ledger.cancel_order_atomic(
            order_id=order_id, reason=reason, now_ts=now_ts
        )

    async def cancel_all_orders(
        self,
        *,
        fee_map: dict[str, FeeSchedule] | None = None,
    ) -> int:
        open_orders = await self._ledger.list_orders(
            states=("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED")
        )
        self.last_cancel_all_remote_ok = True
        if self._gateway.is_ready:
            remote_ok = await self._gateway.cancel_all()
            if not remote_ok:
                self.last_cancel_all_remote_ok = False
                msg = "[OMS] 远端 CLOB cancel_all() 失败，已保留本地挂单状态并交由对账循环逐笔核验"
                logger.error(msg)
                get_log_ring_buffer().add_event("ERROR", msg, logger_name="OMS")
                return 0

        cancelled = 0
        now_ts = self._clock.now_ts()
        for o in open_orders:
            clob_id = o.get("clob_order_id")
            state = o["state"]
            # Do not blindly drop RECONCILING/SIGNED_PENDING orphans lacking clob_order_id;
            # CLOB /cancel-all only cancels resting orders, not instant-filled IOC/FOK orders.
            if not clob_id and state in ("SIGNED_PENDING", "RECONCILING") and self._gateway.is_ready:
                continue

            prev_filled = Decimal(str(o.get("shares_filled") or "0"))
            matched_sz = _ZERO
            px = Decimal(str(o.get("avg_fill_price") or o["limit_price"]))
            if clob_id and self._gateway.is_ready:
                remote = await self._gateway.get_order(clob_id)
                if remote:
                    matched_sz = Decimal(str(remote.get("size_matched") or "0"))
                    px = Decimal(str(remote.get("price") or px))

            cum_filled = max(matched_sz, prev_filled)
            if cum_filled > _ZERO:
                fs = (fee_map or {}).get(o["market_id"], FeeSchedule())
                await self._ledger.apply_fill(
                    order_id=o["order_id"],
                    cumulative_filled_shares=cum_filled,
                    fill_price=px,
                    fee_schedule=fs,
                    is_maker=bool(o.get("post_only")),
                    is_final=True,
                    now_ts=now_ts,
                )
                cancelled += 1
            else:
                ok = await self._ledger.cancel_order_atomic(
                    order_id=o["order_id"], reason="一键全部撤单", now_ts=now_ts
                )
                if ok:
                    cancelled += 1
        return cancelled
