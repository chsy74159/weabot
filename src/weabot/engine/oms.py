"""Pure Live Order Management System (OMS) with Pre-Flight WAL, orphan recovery, and partial-fill preservation."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

from ..adapters.polymarket_clob import ClobSubmitResult, OrderSigner, PolymarketClobAdapter
from ..domain.clock import Clock
from ..domain.fees import FeeSchedule
from ..domain.orders import TERMINAL_ORDER_STATES, OrderIntent, compute_gtd_chain_expiration
from ..logging_utils import get_log_ring_buffer
from ..persistence.ledger import AsyncLedger, infer_row_protocol_version
from .risk_gate import RiskDecision

logger = logging.getLogger("OMS")
_ZERO = Decimal("0")
_REMOTE_FILLED_STATUSES: frozenset[str] = frozenset({"matched", "filled"})
_REMOTE_CANCELED_STATUSES: frozenset[str] = frozenset({
    "canceled",
    "cancelled",
    "canceled_market_resolved",
    "expired",
    "invalid",
    "unmatched",
    "rejected",
    "failed",
})
_REMOTE_TERMINAL_STATUSES: frozenset[str] = _REMOTE_FILLED_STATUSES | _REMOTE_CANCELED_STATUSES


def _is_remote_canceled_status(status: str) -> bool:
    s = status.strip().lower()
    return s in _REMOTE_CANCELED_STATUSES or s.startswith("cancel")


def _is_remote_terminal_status(status: str) -> bool:
    s = status.strip().lower()
    return s in _REMOTE_FILLED_STATUSES or _is_remote_canceled_status(s)


def _fallback_order_price(ord_row: dict[str, Any]) -> Decimal:
    """Return positive avg_fill_price if recorded, otherwise fall back to limit_price."""
    raw_avg = ord_row.get("avg_fill_price")
    if raw_avg is not None and str(raw_avg).strip() != "":
        try:
            avg_px = Decimal(str(raw_avg))
            if avg_px > _ZERO:
                return avg_px
        except Exception:
            pass
    return Decimal(str(ord_row["limit_price"]))


def _resolve_remote_price(remote: dict[str, Any], fallback: Decimal) -> Decimal:
    raw = remote.get("price")
    if raw is not None and str(raw).strip() != "":
        try:
            px = Decimal(str(raw))
            if px > _ZERO:
                return px
        except Exception:
            pass
    return fallback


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
        on_buy_fill: Callable[..., None] | None = None,
        should_abort_submit: Callable[[OrderIntent], bool] | Callable[[], bool] | None = None,
        wallet_cash_reader: Callable[[], Decimal | None] | None = None,
        wallet_pusd_reader: Callable[[], Decimal | None] | None = None,
    ):
        self._clock = clock
        self._ledger = ledger
        self._gateway = gateway
        self._on_buy_fill = on_buy_fill
        self._should_abort_submit = should_abort_submit
        self._wallet_cash_reader = wallet_cash_reader
        self._wallet_pusd_reader = wallet_pusd_reader
        self._orphan_alert_last_ts: dict[str, float] = {}
        self._inflight_submits: set[str] = set()
        self._order_locks: dict[str, asyncio.Lock] = {}
        self._order_lock_refs: dict[str, int] = {}
        self._terminal_order_locks: set[str] = set()
        self.last_cancel_all_remote_ok: bool = True

    def _check_abort_submit(self, intent: OrderIntent) -> bool:
        if self._should_abort_submit is None:
            return False
        params = inspect.signature(self._should_abort_submit).parameters
        if not params:
            return bool(self._should_abort_submit())  # type: ignore[call-arg]
        return bool(self._should_abort_submit(intent))  # type: ignore[arg-type]

    @asynccontextmanager
    async def _lock_order(self, order_id: str) -> AsyncIterator[None]:
        lock = self._order_locks.get(order_id)
        if lock is None:
            lock = asyncio.Lock()
            self._order_locks[order_id] = lock
        self._order_lock_refs[order_id] = self._order_lock_refs.get(order_id, 0) + 1
        try:
            async with lock:
                yield
        finally:
            refs = self._order_lock_refs.get(order_id, 1) - 1
            if refs <= 0:
                self._order_lock_refs.pop(order_id, None)
                if order_id in self._terminal_order_locks:
                    self._terminal_order_locks.discard(order_id)
                    self._order_locks.pop(order_id, None)
            else:
                self._order_lock_refs[order_id] = refs

    async def _apply_fill_and_notify(
        self,
        *,
        order_id: str,
        side: str,
        cumulative_filled_shares: Decimal,
        fill_price: Decimal,
        fee_schedule: FeeSchedule,
        is_maker: bool,
        is_final: bool,
        clob_order_id: str | None = None,
        now_ts: float | None = None,
        protocol_version: str = "",
    ) -> Decimal:
        fill_ts = self._clock.now_ts() if now_ts is None else now_ts
        notified = False

        def _notify_buy_fill(spent: Decimal, pv: str) -> None:
            if self._on_buy_fill is None or str(side).upper() != "BUY" or spent <= _ZERO:
                return
            if len(inspect.signature(self._on_buy_fill).parameters) >= 3:
                self._on_buy_fill(spent, fill_ts, pv)
            else:
                self._on_buy_fill(spent, fill_ts)

        def _handle_committed(spent: Decimal, pv: str = "") -> None:
            nonlocal notified
            if self._on_buy_fill is not None and str(side).upper() == "BUY" and spent > _ZERO:
                _notify_buy_fill(spent, pv or protocol_version)
                notified = True

        apply_kwargs: dict[str, Any] = {
            "order_id": order_id,
            "cumulative_filled_shares": cumulative_filled_shares,
            "fill_price": fill_price,
            "fee_schedule": fee_schedule,
            "is_maker": is_maker,
            "is_final": is_final,
            "clob_order_id": clob_order_id,
            "now_ts": fill_ts,
        }
        if (
            self._on_buy_fill is not None
            and str(side).upper() == "BUY"
            and "on_committed" in inspect.signature(self._ledger.apply_fill).parameters
        ):
            apply_kwargs["on_committed"] = _handle_committed

        delta_shares = await self._ledger.apply_fill(**apply_kwargs)
        if (
            not notified
            and delta_shares > _ZERO
            and str(side).upper() == "BUY"
            and self._on_buy_fill is not None
        ):
            eff_fee = fee_schedule.total_fee_usdc(delta_shares, fill_price, is_maker=is_maker)
            spent = (delta_shares * fill_price) + eff_fee
            if spent > _ZERO:
                _notify_buy_fill(spent, protocol_version)
        return delta_shares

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

    async def _resolve_execution_price(
        self,
        *,
        ord_row: dict[str, Any],
        remote: dict[str, Any],
        clob_id: str | None,
        target_cum_shares: Decimal,
        is_maker: bool,
        fallback: Decimal,
        remote_trades: list[dict[str, Any]] | None = None,
        trades_fetched: bool = False,
    ) -> tuple[Decimal, list[dict[str, Any]] | None, bool]:
        """Resolve marginal execution VWAP for newly matched shares, querying /data/trades for non-postOnly orders."""
        for explicit_key in ("avg_fill_price", "avgPrice", "match_price"):
            raw_exp = remote.get(explicit_key)
            if raw_exp is not None and str(raw_exp).strip() != "":
                try:
                    exp_px = Decimal(str(raw_exp))
                    if exp_px > _ZERO:
                        return exp_px, remote_trades, trades_fetched
                except Exception:
                    pass

        prev_filled = Decimal(str(ord_row.get("shares_filled") or "0"))
        if not is_maker and target_cum_shares > prev_filled and self._gateway.is_ready:
            if not trades_fetched and remote_trades is None:
                remote_trades = await self._get_trades()
                trades_fetched = True
            if remote_trades:
                tr_shares, tr_vwap = self._match_orphan_trades(
                    ord_row, remote_trades, clob_id=clob_id
                )
                if tr_shares > _ZERO and tr_vwap > _ZERO:
                    if prev_filled > _ZERO and tr_shares > prev_filled:
                        prev_avg = _fallback_order_price(ord_row)
                        delta_notional = (tr_shares * tr_vwap) - (prev_filled * prev_avg)
                        if delta_notional > _ZERO:
                            return (
                                delta_notional / (tr_shares - prev_filled),
                                remote_trades,
                                trades_fetched,
                            )
                    return tr_vwap, remote_trades, trades_fetched

        return _resolve_remote_price(remote, fallback), remote_trades, trades_fetched

    async def submit_intent(
        self,
        *,
        intent: OrderIntent,
        risk: RiskDecision,
        allow_multi_same_side: bool,
        allow_existing_position_topup: bool = False,
        fee_schedule: FeeSchedule | None = None,
        wallet_cash_usdc: Decimal | None = None,
        wallet_cash_reader: Callable[[], Decimal | None] | None = None,
        wallet_pusd_usdc: Decimal | None = None,
        wallet_pusd_reader: Callable[[], Decimal | None] | None = None,
    ) -> ExecutionOutcome:
        if not risk.approved or risk.adjusted_intent is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", risk.reason)

        if not self._gateway.is_ready:
            return ExecutionOutcome(False, None, "REJECTED_RISK", "未配置实盘私钥签名器")

        eff_intent = risk.adjusted_intent
        eff_meta = eff_intent.metadata or {}
        intent_proto = str(eff_meta.get("protocol_version") or "").strip().lower()
        if intent_proto not in ("v1", "v2"):
            ex_m = str(eff_meta.get("exchange_version") or "").strip()
            if ex_m == "3":
                intent_proto = "v2"
            elif ex_m == "2":
                intent_proto = "v1"
            else:
                intent_proto = ""
        if not intent_proto:
            intent_proto = infer_row_protocol_version(
                intent_proto, eff_intent.token_id, eff_intent.counter_token_id
            )

        eff_cash_reader = wallet_cash_reader if wallet_cash_reader is not None else self._wallet_cash_reader
        eff_wallet_cash = eff_cash_reader() if eff_cash_reader is not None else wallet_cash_usdc
        eff_pusd_reader = wallet_pusd_reader if wallet_pusd_reader is not None else self._wallet_pusd_reader
        eff_wallet_pusd = eff_pusd_reader() if eff_pusd_reader is not None else wallet_pusd_usdc
        if eff_intent.side == "BUY" and eff_wallet_cash is None:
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

        reserve_kwargs: dict[str, Any] = {
            "intent": eff_intent,
            "order_hash": order_hash,
            "chain_expiration_ts": chain_exp,
            "local_deadline_ts": local_deadline,
            "city_daily_cap": risk.city_daily_cap,
            "target_cap": risk.target_cap,
            "allow_multi_strategy_same_side": allow_multi_same_side,
            "allow_existing_position_topup": allow_existing_position_topup,
            "wallet_cash_usdc": eff_wallet_cash,
            "now_ts": now_ts,
        }
        reserve_params = inspect.signature(self._ledger.reserve_and_create_intent).parameters
        if eff_cash_reader is not None and "wallet_cash_reader" in reserve_params:
            reserve_kwargs["wallet_cash_reader"] = eff_cash_reader
        if (eff_pusd_reader is not None or wallet_pusd_usdc is not None) and "wallet_pusd_usdc" in reserve_params:
            reserve_kwargs["wallet_pusd_usdc"] = eff_wallet_pusd
            if eff_pusd_reader is not None and "wallet_pusd_reader" in reserve_params:
                reserve_kwargs["wallet_pusd_reader"] = eff_pusd_reader

        reserve = await self._ledger.reserve_and_create_intent(**reserve_kwargs)
        if not reserve.accepted or reserve.order_id is None:
            return ExecutionOutcome(False, None, "REJECTED_RISK", reserve.reason)

        order_id = reserve.order_id
        self._inflight_submits.add(order_id)
        try:
            if self._check_abort_submit(eff_intent):
                await self._ledger.cancel_order_atomic(
                    order_id=order_id,
                    reason="紧急熔断已激活，拦截在途下单并释放预留资金",
                    now_ts=self._clock.now_ts(),
                )
                return ExecutionOutcome(
                    False,
                    order_id,
                    "CANCELLED",
                    "紧急熔断已激活，已取消在途下单",
                )

            res = await self._gateway.submit_order(
                prepared,
                order_hash,
                intent=eff_intent,
                is_limit=is_limit,
            )
            if res.mapped_state == "FILLED":
                if res.filled_shares > _ZERO and res.avg_fill_price > _ZERO:
                    sh = res.filled_shares
                    px = res.avg_fill_price
                    await self._apply_fill_and_notify(
                        order_id=order_id,
                        side=eff_intent.side,
                        cumulative_filled_shares=sh,
                        fill_price=px,
                        fee_schedule=fee_schedule or FeeSchedule(),
                        is_maker=is_limit and eff_intent.post_only,
                        is_final=True,
                        clob_order_id=res.clob_order_id,
                        now_ts=self._clock.now_ts(),
                        protocol_version=intent_proto,
                    )
                    return ExecutionOutcome(True, order_id, "FILLED", f"已成交 {sh}@{px:.4f}")

                # CLOB returned matched without exact filled_shares / avg_fill_price -> verify before finalizing!
                await self._ledger.mark_order_submitted(
                    order_id=order_id,
                    new_state="RECONCILING",
                    clob_order_id=res.clob_order_id,
                    error_msg="matched响应缺少精确成交量/均价，核验订单详情",
                    now_ts=self._clock.now_ts(),
                )
                lookup_id = res.clob_order_id or order_hash
                if lookup_id and self._gateway.is_ready:
                    lookup_state, remote = await self._lookup_order(lookup_id)
                    if lookup_state == "FOUND" and remote is not None:
                        matched_sz = Decimal(str(remote.get("size_matched") or "0"))
                        verified_sz = matched_sz if matched_sz > _ZERO else res.filled_shares
                        ord_snap = await self._ledger.get_order(order_id) or {
                            "order_id": order_id,
                            "order_hash": order_hash,
                            "clob_order_id": res.clob_order_id,
                            "limit_price": str(eff_intent.limit_price),
                            "shares_filled": "0",
                        }
                        remote_px, _, _ = await self._resolve_execution_price(
                            ord_row=ord_snap,
                            remote=remote,
                            clob_id=res.clob_order_id or lookup_id,
                            target_cum_shares=verified_sz,
                            is_maker=is_limit and eff_intent.post_only,
                            fallback=_ZERO,
                        )
                        verified_px = remote_px if remote_px > _ZERO else res.avg_fill_price
                        r_status = str(remote.get("status") or "").strip().lower()
                        if verified_sz > _ZERO and verified_px > _ZERO:
                            if r_status == "live":
                                await self._apply_fill_and_notify(
                                    order_id=order_id,
                                    side=eff_intent.side,
                                    cumulative_filled_shares=verified_sz,
                                    fill_price=verified_px,
                                    fee_schedule=fee_schedule or FeeSchedule(),
                                    is_maker=is_limit and eff_intent.post_only,
                                    is_final=False,
                                    clob_order_id=res.clob_order_id,
                                    now_ts=self._clock.now_ts(),
                                    protocol_version=intent_proto,
                                )
                                return ExecutionOutcome(
                                    True,
                                    order_id,
                                    "PARTIALLY_FILLED",
                                    f"已核验部分成交 {verified_sz}@{verified_px:.4f}",
                                )
                            if (
                                r_status in _REMOTE_FILLED_STATUSES
                                or _is_remote_canceled_status(r_status)
                                or r_status == ""
                            ):
                                await self._apply_fill_and_notify(
                                    order_id=order_id,
                                    side=eff_intent.side,
                                    cumulative_filled_shares=verified_sz,
                                    fill_price=verified_px,
                                    fee_schedule=fee_schedule or FeeSchedule(),
                                    is_maker=is_limit and eff_intent.post_only,
                                    is_final=True,
                                    clob_order_id=res.clob_order_id,
                                    now_ts=self._clock.now_ts(),
                                    protocol_version=intent_proto,
                                )
                                return ExecutionOutcome(
                                    True,
                                    order_id,
                                    "FILLED",
                                    f"已核验成交 {verified_sz}@{verified_px:.4f}",
                                )
                return ExecutionOutcome(
                    True,
                    order_id,
                    "RECONCILING",
                    "matched响应缺少精确成交量/均价，已转入对账核验",
                )

            if (
                res.mapped_state in ("LIVE_OPEN", "PARTIALLY_FILLED")
                and res.filled_shares > _ZERO
                and res.avg_fill_price > _ZERO
            ):
                is_full = res.filled_shares >= eff_intent.shares and eff_intent.shares > _ZERO
                await self._apply_fill_and_notify(
                    order_id=order_id,
                    side=eff_intent.side,
                    cumulative_filled_shares=res.filled_shares,
                    fill_price=res.avg_fill_price,
                    fee_schedule=fee_schedule or FeeSchedule(),
                    is_maker=is_limit and eff_intent.post_only,
                    is_final=is_full,
                    clob_order_id=res.clob_order_id,
                    now_ts=self._clock.now_ts(),
                    protocol_version=intent_proto,
                )
                eff_state = "FILLED" if is_full else "PARTIALLY_FILLED"
                if not is_full and self._check_abort_submit(eff_intent):
                    cancelled = await self.cancel_order(
                        order_id=order_id,
                        reason="在途下单完成后触发紧急熔断撤单",
                        fee_schedule=fee_schedule,
                    )
                    post_row = await self._ledger.get_order(order_id)
                    post_state = (
                        post_row["state"]
                        if post_row is not None
                        else ("CANCELLED" if cancelled else eff_state)
                    )
                    return ExecutionOutcome(
                        post_state == "FILLED",
                        order_id,
                        post_state,
                        "在途下单完成后触发紧急熔断撤单",
                    )
                return ExecutionOutcome(
                    True,
                    order_id,
                    eff_state,
                    f"已成交 {res.filled_shares}@{res.avg_fill_price:.4f}"
                    if is_full
                    else f"部分成交 {res.filled_shares}@{res.avg_fill_price:.4f}",
                )

            await self._ledger.mark_order_submitted(
                order_id=order_id,
                new_state=res.mapped_state,
                clob_order_id=res.clob_order_id,
                error_msg=res.error_msg,
                now_ts=self._clock.now_ts(),
            )
            if res.mapped_state in ("LIVE_OPEN", "LIVE_DELAYED") and self._check_abort_submit(eff_intent):
                cancelled = await self.cancel_order(
                    order_id=order_id,
                    reason="在途下单完成后触发紧急熔断撤单",
                    fee_schedule=fee_schedule,
                )
                post_row = await self._ledger.get_order(order_id)
                post_state = (
                    post_row["state"]
                    if post_row is not None
                    else ("CANCELLED" if cancelled else res.mapped_state)
                )
                return ExecutionOutcome(
                    post_state == "FILLED",
                    order_id,
                    post_state,
                    "在途下单完成后触发紧急熔断撤单",
                )
            accepted = res.mapped_state in ("LIVE_OPEN", "LIVE_DELAYED", "RECONCILING")
            return ExecutionOutcome(
                accepted,
                order_id,
                res.mapped_state,
                res.error_msg or f"订单状态={res.mapped_state}",
            )
        finally:
            self._inflight_submits.discard(order_id)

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

        # Fetch open orders & recent trades once if any non-inflight order is missing clob_order_id (orphan recovery)
        has_orphans = any(
            not o.get("clob_order_id") and o["order_id"] not in self._inflight_submits
            for o in active
        )
        remote_open_list: list[dict[str, Any]] | None = None
        remote_trades: list[dict[str, Any]] | None = None
        trades_fetched = False
        if has_orphans and self._gateway.is_ready:
            remote_open_list = await self._gateway.get_open_orders()
            remote_trades = await self._get_trades()
            trades_fetched = True

        claimed_clob_ids: set[str] = {
            str(o["clob_order_id"]).lower()
            for o in active
            if o.get("clob_order_id")
        }

        for ord_row in active:
            order_id = ord_row["order_id"]
            if order_id in self._inflight_submits:
                continue
            try:
                async with self._lock_order(order_id):
                    if order_id in self._inflight_submits:
                        continue
                    fresh_row = await self._ledger.get_order(order_id)
                    if fresh_row is None or fresh_row["state"] in TERMINAL_ORDER_STATES:
                        self._terminal_order_locks.add(order_id)
                        continue
                    ord_row = fresh_row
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
                        await self._cancel_order_locked(
                            order_id=order_id, reason="本地 GTD 挂单超时撤单", fee_schedule=fs
                        )
                        continue

                    # 2. Recover orphaned RECONCILING / SIGNED_PENDING orders lacking clob_order_id
                    clob_id = ord_row.get("clob_order_id")
                    if not clob_id:
                        cur_ts = self._clock.now_ts()
                        created_ts = float(ord_row.get("created_ts") or cur_ts)
                        age = cur_ts - created_ts
                        # Avoid racing an in-flight submit_order() HTTP call for fresh SIGNED_PENDING rows
                        if state == "SIGNED_PENDING" and age < 15.0:
                            continue

                        order_hash = str(ord_row.get("order_hash") or "").strip()
                        oh_lower = order_hash.lower()

                        # Primary check 1: deterministic EIP-712 order_hash exact match in open orders
                        if remote_open_list is not None and oh_lower:
                            exact_open = next(
                                (
                                    r
                                    for r in remote_open_list
                                    if (
                                        (rid := str(r.get("id") or r.get("orderID") or "").lower())
                                        and rid not in claimed_clob_ids
                                        and rid == oh_lower
                                    )
                                ),
                                None,
                            )
                            if exact_open is not None:
                                found_id = str(exact_open.get("id") or exact_open.get("orderID") or "")
                                if found_id:
                                    claimed_clob_ids.add(found_id.lower())
                                    await self._ledger.mark_order_submitted(
                                        order_id=order_id,
                                        new_state="LIVE_OPEN",
                                        clob_order_id=found_id,
                                        now_ts=self._clock.now_ts(),
                                    )
                                    continue

                        # Primary check 2: query CLOB directly by deterministic EIP-712 order_hash
                        lookup_state = "ERROR"
                        remote_by_hash: dict[str, Any] | None = None
                        if order_hash and self._gateway.is_ready:
                            lookup_state, remote_by_hash = await self._lookup_order(order_hash)
                            if lookup_state == "FOUND" and remote_by_hash is not None:
                                found_id = str(
                                    remote_by_hash.get("id") or remote_by_hash.get("orderID") or order_hash
                                )
                                claimed_clob_ids.add(found_id.lower())
                                remote_trades, trades_fetched = await self._reconcile_remote_order(
                                    ord_row=ord_row,
                                    remote=remote_by_hash,
                                    clob_id=found_id,
                                    fs=fs,
                                    is_maker=is_maker,
                                    now_ts=self._clock.now_ts(),
                                    remote_trades=remote_trades,
                                    trades_fetched=trades_fetched,
                                )
                                continue

                        # Secondary check 1: tightened fuzzy fallback on remote open orders
                        if remote_open_list is not None:
                            matched_remote = self._match_orphan_order(
                                ord_row,
                                remote_open_list,
                                exclude_ids=claimed_clob_ids,
                                active_orders=active,
                            )
                            if matched_remote is not None:
                                found_id = str(matched_remote.get("id") or matched_remote.get("orderID") or "")
                                if found_id:
                                    claimed_clob_ids.add(found_id.lower())
                                    await self._ledger.mark_order_submitted(
                                        order_id=order_id,
                                        new_state="LIVE_OPEN",
                                        clob_order_id=found_id,
                                        now_ts=self._clock.now_ts(),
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
                                await self._apply_fill_and_notify(
                                    order_id=order_id,
                                    side=ord_row["side"],
                                    cumulative_filled_shares=max(tr_shares, prev_filled),
                                    fill_price=tr_vwap,
                                    fee_schedule=fs,
                                    is_maker=is_maker,
                                    is_final=is_final,
                                    clob_order_id=order_hash,
                                    now_ts=self._clock.now_ts(),
                                    protocol_version=infer_row_protocol_version(ord_row.get("protocol_version"), ord_row.get("token_id"), ord_row.get("counter_token_id")),
                                )
                                if is_final:
                                    self._terminal_order_locks.add(order_id)
                                continue

                        # Only release reserved funds after 90s when ALL 3 channels definitively confirm absence!
                        cur_ts = self._clock.now_ts()
                        age = cur_ts - created_ts
                        if age >= 90.0:
                            confirmed_absent = (
                                remote_open_list is not None
                                and lookup_state == "NOT_FOUND"
                                and remote_trades is not None
                            )
                            if confirmed_absent:
                                self._orphan_alert_last_ts.pop(order_id, None)
                                cancelled_ok = await self._ledger.cancel_order_atomic(
                                    order_id=order_id,
                                    reason="孤儿 RECONCILING 订单经挂单/详情/成交记录三重核验未上链，已安全释放冻结资金",
                                    now_ts=cur_ts,
                                )
                                if cancelled_ok:
                                    self._terminal_order_locks.add(order_id)
                            else:
                                # Fail-Closed: never auto-release funds when verification is inconclusive
                                last_alert = self._orphan_alert_last_ts.get(order_id, 0.0)
                                if (cur_ts - last_alert) >= 60.0:
                                    self._orphan_alert_last_ts[order_id] = cur_ts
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
                    remote_trades, trades_fetched = await self._reconcile_remote_order(
                        ord_row=ord_row,
                        remote=remote,
                        clob_id=clob_id,
                        fs=fs,
                        is_maker=is_maker,
                        now_ts=self._clock.now_ts(),
                        remote_trades=remote_trades,
                        trades_fetched=trades_fetched,
                    )
            except Exception as exc:
                oid = ord_row.get("order_id", "<unknown>")
                city = ord_row.get("city", "")
                msg = f"[OMS] 对账订单 {oid} 异常: {exc}"
                logger.error(msg, exc_info=True)
                get_log_ring_buffer().add_event("ERROR", msg, city=city, logger_name="OMS")

    async def _reconcile_remote_order(
        self,
        *,
        ord_row: dict[str, Any],
        remote: dict[str, Any],
        clob_id: str,
        fs: FeeSchedule,
        is_maker: bool,
        now_ts: float | None = None,
        remote_trades: list[dict[str, Any]] | None = None,
        trades_fetched: bool = False,
    ) -> tuple[list[dict[str, Any]] | None, bool]:
        order_id = ord_row["order_id"]
        state = ord_row["state"]
        r_status = str(remote.get("status") or "").strip().lower()
        matched_sz = Decimal(str(remote.get("size_matched") or "0"))
        prev_filled = Decimal(str(ord_row.get("shares_filled") or "0"))
        eff_ts = self._clock.now_ts() if now_ts is None else now_ts

        if r_status in _REMOTE_FILLED_STATUSES:
            final_sz = matched_sz if matched_sz > _ZERO else Decimal(str(ord_row["shares_requested"]))
            target_cum = max(final_sz, prev_filled)
            px, remote_trades, trades_fetched = await self._resolve_execution_price(
                ord_row=ord_row,
                remote=remote,
                clob_id=clob_id,
                target_cum_shares=target_cum,
                is_maker=is_maker,
                fallback=_fallback_order_price(ord_row),
                remote_trades=remote_trades,
                trades_fetched=trades_fetched,
            )
            await self._apply_fill_and_notify(
                order_id=order_id,
                side=ord_row["side"],
                cumulative_filled_shares=target_cum,
                fill_price=px,
                fee_schedule=fs,
                is_maker=is_maker,
                is_final=True,
                clob_order_id=clob_id,
                now_ts=eff_ts,
                protocol_version=infer_row_protocol_version(ord_row.get("protocol_version"), ord_row.get("token_id"), ord_row.get("counter_token_id")),
            )
            self._terminal_order_locks.add(order_id)
        elif _is_remote_canceled_status(r_status):
            # Preserve partial fills instead of discarding filled position!
            cum_filled = max(matched_sz, prev_filled)
            if cum_filled > _ZERO:
                px, remote_trades, trades_fetched = await self._resolve_execution_price(
                    ord_row=ord_row,
                    remote=remote,
                    clob_id=clob_id,
                    target_cum_shares=cum_filled,
                    is_maker=is_maker,
                    fallback=_fallback_order_price(ord_row),
                    remote_trades=remote_trades,
                    trades_fetched=trades_fetched,
                )
                await self._apply_fill_and_notify(
                    order_id=order_id,
                    side=ord_row["side"],
                    cumulative_filled_shares=cum_filled,
                    fill_price=px,
                    fee_schedule=fs,
                    is_maker=is_maker,
                    is_final=True,
                    clob_order_id=clob_id,
                    now_ts=eff_ts,
                    protocol_version=infer_row_protocol_version(ord_row.get("protocol_version"), ord_row.get("token_id"), ord_row.get("counter_token_id")),
                )
                self._terminal_order_locks.add(order_id)
            else:
                cancelled_ok = await self._ledger.cancel_order_atomic(
                    order_id=order_id,
                    reason=f"CLOB 远端状态同步={r_status}",
                    now_ts=eff_ts,
                )
                if cancelled_ok:
                    self._terminal_order_locks.add(order_id)
        elif r_status == "live":
            if matched_sz > prev_filled:
                px, remote_trades, trades_fetched = await self._resolve_execution_price(
                    ord_row=ord_row,
                    remote=remote,
                    clob_id=clob_id,
                    target_cum_shares=matched_sz,
                    is_maker=is_maker,
                    fallback=_fallback_order_price(ord_row),
                    remote_trades=remote_trades,
                    trades_fetched=trades_fetched,
                )
                await self._apply_fill_and_notify(
                    order_id=order_id,
                    side=ord_row["side"],
                    cumulative_filled_shares=matched_sz,
                    fill_price=px,
                    fee_schedule=fs,
                    is_maker=is_maker,
                    is_final=False,
                    clob_order_id=clob_id,
                    now_ts=eff_ts,
                    protocol_version=infer_row_protocol_version(ord_row.get("protocol_version"), ord_row.get("token_id"), ord_row.get("counter_token_id")),
                )
            elif state not in ("LIVE_OPEN", "PARTIALLY_FILLED") or not ord_row.get("clob_order_id"):
                target_live: Any = "PARTIALLY_FILLED" if state == "PARTIALLY_FILLED" else "LIVE_OPEN"
                await self._ledger.mark_order_submitted(
                    order_id=order_id,
                    new_state=target_live,
                    clob_order_id=clob_id,
                    now_ts=eff_ts,
                )
        return remote_trades, trades_fetched

    @staticmethod
    def _match_orphan_order(
        ord_row: dict[str, Any],
        remote_open_list: list[dict[str, Any]],
        *,
        exclude_ids: set[str] | None = None,
        active_orders: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        oh = str(ord_row.get("order_hash") or "").lower()
        tok = str(ord_row.get("token_id") or "")
        side = str(ord_row.get("side") or "").upper()
        order_id = str(ord_row.get("order_id") or "")
        excluded = exclude_ids or set()
        for r in remote_open_list:
            rid = str(r.get("id") or r.get("orderID") or "").lower()
            if rid and rid in excluded:
                continue
            if oh and rid and rid == oh:
                return r

        if active_orders is not None:
            has_sibling = any(
                str(o.get("order_id") or "") != order_id
                and str(o.get("token_id") or "") == tok
                and str(o.get("side") or "").upper() == side
                for o in active_orders
            )
            if has_sibling:
                return None

        raw_req_size = ord_row.get("shares_requested")
        fuzzy_matches: list[dict[str, Any]] = []
        for r in remote_open_list:
            rid = str(r.get("id") or r.get("orderID") or "").lower()
            if rid and rid in excluded:
                continue
            r_tok = str(r.get("asset_id") or r.get("token_id") or "")
            r_side = str(r.get("side") or "").upper()
            if r_tok == tok and r_side == side:
                try:
                    if Decimal(str(r.get("price") or "0")) != Decimal(str(ord_row["limit_price"])):
                        continue
                    raw_r_size = r.get("original_size")
                    if raw_r_size is None:
                        raw_r_size = r.get("originalSize")
                    if raw_req_size is None or raw_r_size is None:
                        continue
                    if Decimal(str(raw_r_size)) == Decimal(str(raw_req_size)):
                        fuzzy_matches.append(r)
                except Exception as exc:
                    logger.debug(
                        "[OMS] Failed comparing orphan order price for %s: %s",
                        ord_row.get("order_id"),
                        exc,
                    )
        if len(fuzzy_matches) == 1:
            return fuzzy_matches[0]
        return None

    @staticmethod
    def _match_orphan_trades(
        ord_row: dict[str, Any],
        remote_trades: list[dict[str, Any]],
        *,
        clob_id: str | None = None,
    ) -> tuple[Decimal, Decimal]:
        match_ids = {
            str(raw_id).strip().lower()
            for raw_id in (ord_row.get("order_hash"), ord_row.get("clob_order_id"), clob_id)
            if raw_id and str(raw_id).strip()
        }
        if not match_ids:
            return _ZERO, _ZERO
        fallback_px = Decimal(str(ord_row.get("limit_price") or "0"))
        total_sh = _ZERO
        total_notional = _ZERO
        for tr in remote_trades:
            taker_id = str(tr.get("taker_order_id") or "").strip().lower()
            if taker_id in match_ids:
                try:
                    sz = Decimal(str(tr.get("size") or "0"))
                    px = Decimal(str(tr.get("price") or fallback_px))
                    if sz > _ZERO:
                        total_sh += sz
                        total_notional += sz * px
                except Exception as exc:
                    logger.debug(
                        "[OMS] Failed parsing orphan taker trade for %s: %s",
                        ord_row.get("order_id"),
                        exc,
                    )
            for mo in tr.get("maker_orders") or []:
                if not isinstance(mo, dict):
                    continue
                mo_id = str(mo.get("order_id") or "").strip().lower()
                if mo_id in match_ids:
                    try:
                        sz = Decimal(str(mo.get("matched_amount") or mo.get("size") or "0"))
                        px = Decimal(str(mo.get("price") or tr.get("price") or fallback_px))
                        if sz > _ZERO:
                            total_sh += sz
                            total_notional += sz * px
                    except Exception as exc:
                        logger.debug(
                            "[OMS] Failed parsing orphan maker trade for %s: %s",
                            ord_row.get("order_id"),
                            exc,
                        )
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
        async with self._lock_order(order_id):
            return await self._cancel_order_locked(
                order_id=order_id,
                reason=reason,
                fee_schedule=fee_schedule,
            )

    async def _cancel_order_locked(
        self,
        *,
        order_id: str,
        reason: str = "用户手动撤单",
        fee_schedule: FeeSchedule | None = None,
    ) -> bool:
        ord_row = await self._ledger.get_order(order_id)
        if ord_row is None:
            return False
        state = ord_row["state"]
        if state in TERMINAL_ORDER_STATES:
            self._terminal_order_locks.add(order_id)
            return False
        clob_id = ord_row.get("clob_order_id")
        is_maker = bool(ord_row.get("post_only"))
        fs = fee_schedule or FeeSchedule()
        prev_filled = Decimal(str(ord_row.get("shares_filled") or "0"))

        if not clob_id and state in ("SIGNED_PENDING", "RECONCILING") and self._gateway.is_ready:
            msg = f"[OMS] 拒绝盲目本地撤销未确认上链订单 {order_id} (state={state})，交由三重对账器核验"
            logger.warning(msg)
            get_log_ring_buffer().add_event("WARNING", msg, city=ord_row.get("city", ""), logger_name="OMS")
            return False

        if clob_id:
            cancel_trades: list[dict[str, Any]] | None = None
            cancel_trades_fetched = False
            pre_state, pre_remote = await self._lookup_order(clob_id)
            pre_matched = _ZERO
            pre_px = _fallback_order_price(ord_row)
            if pre_state == "FOUND" and pre_remote is not None:
                pre_matched = Decimal(str(pre_remote.get("size_matched") or "0"))
                r_status = str(pre_remote.get("status") or "").strip().lower()
                if r_status in _REMOTE_FILLED_STATUSES:
                    final_sz = pre_matched if pre_matched > _ZERO else Decimal(str(ord_row["shares_requested"]))
                    target_cum = max(final_sz, prev_filled)
                    pre_px, cancel_trades, cancel_trades_fetched = await self._resolve_execution_price(
                        ord_row=ord_row,
                        remote=pre_remote,
                        clob_id=clob_id,
                        target_cum_shares=target_cum,
                        is_maker=is_maker,
                        fallback=pre_px,
                        remote_trades=cancel_trades,
                        trades_fetched=cancel_trades_fetched,
                    )
                    await self._apply_fill_and_notify(
                        order_id=order_id,
                        side=ord_row["side"],
                        cumulative_filled_shares=target_cum,
                        fill_price=pre_px,
                        fee_schedule=fs,
                        is_maker=is_maker,
                        is_final=True,
                        now_ts=self._clock.now_ts(),
                        protocol_version=infer_row_protocol_version(ord_row.get("protocol_version"), ord_row.get("token_id"), ord_row.get("counter_token_id")),
                    )
                    self._terminal_order_locks.add(order_id)
                    return True
                if pre_matched > prev_filled:
                    pre_px, cancel_trades, cancel_trades_fetched = await self._resolve_execution_price(
                        ord_row=ord_row,
                        remote=pre_remote,
                        clob_id=clob_id,
                        target_cum_shares=pre_matched,
                        is_maker=is_maker,
                        fallback=pre_px,
                        remote_trades=cancel_trades,
                        trades_fetched=cancel_trades_fetched,
                    )
                else:
                    pre_px = _resolve_remote_price(pre_remote, pre_px)

            cancel_ok = await self._gateway.cancel_orders([clob_id])
            if not cancel_ok:
                if pre_state == "FOUND" and pre_matched > prev_filled:
                    await self._apply_fill_and_notify(
                        order_id=order_id,
                        side=ord_row["side"],
                        cumulative_filled_shares=pre_matched,
                        fill_price=pre_px,
                        fee_schedule=fs,
                        is_maker=is_maker,
                        is_final=False,
                        now_ts=self._clock.now_ts(),
                        protocol_version=infer_row_protocol_version(ord_row.get("protocol_version"), ord_row.get("token_id"), ord_row.get("counter_token_id")),
                    )
                return False

            # Re-query AFTER remote cancel succeeds to close TOCTOU fill-loss window
            post_state, post_remote = await self._lookup_order(clob_id)
            if post_state == "ERROR":
                if state != "RECONCILING":
                    await self._ledger.mark_order_submitted(
                        order_id=order_id,
                        new_state="RECONCILING",
                        error_msg="撤单后订单状态查询失败，转入对账防止漏单",
                        now_ts=self._clock.now_ts(),
                    )
                return False

            matched_sz = _ZERO
            px = _fallback_order_price(ord_row)
            if post_remote is not None:
                matched_sz = Decimal(str(post_remote.get("size_matched") or "0"))
                post_status = str(post_remote.get("status") or "").strip().lower()
                if not _is_remote_terminal_status(post_status):
                    if matched_sz > prev_filled:
                        px, cancel_trades, cancel_trades_fetched = await self._resolve_execution_price(
                            ord_row=ord_row,
                            remote=post_remote,
                            clob_id=clob_id,
                            target_cum_shares=matched_sz,
                            is_maker=is_maker,
                            fallback=px,
                            remote_trades=cancel_trades,
                            trades_fetched=cancel_trades_fetched,
                        )
                        await self._apply_fill_and_notify(
                            order_id=order_id,
                            side=ord_row["side"],
                            cumulative_filled_shares=matched_sz,
                            fill_price=px,
                            fee_schedule=fs,
                            is_maker=is_maker,
                            is_final=False,
                            clob_order_id=clob_id,
                            now_ts=self._clock.now_ts(),
                            protocol_version=infer_row_protocol_version(ord_row.get("protocol_version"), ord_row.get("token_id"), ord_row.get("counter_token_id")),
                        )
                    msg = (
                        f"[OMS] 撤单后远端订单 {order_id} (clob_id={clob_id}) 仍处于非终态 "
                        f"status={post_status or '<empty>'}，保留本地活跃状态交由对账循环核验"
                    )
                    logger.warning(msg)
                    get_log_ring_buffer().add_event(
                        "WARNING", msg, city=ord_row.get("city", ""), logger_name="OMS"
                    )
                    return False
                if post_status in _REMOTE_FILLED_STATUSES and matched_sz <= _ZERO:
                    matched_sz = Decimal(str(ord_row["shares_requested"]))
                if matched_sz > prev_filled:
                    px, cancel_trades, cancel_trades_fetched = await self._resolve_execution_price(
                        ord_row=ord_row,
                        remote=post_remote,
                        clob_id=clob_id,
                        target_cum_shares=matched_sz,
                        is_maker=is_maker,
                        fallback=px,
                        remote_trades=cancel_trades,
                        trades_fetched=cancel_trades_fetched,
                    )
                else:
                    px = _resolve_remote_price(post_remote, px)
            elif pre_matched > _ZERO:
                matched_sz = pre_matched
                px = pre_px

            cum_filled = max(matched_sz, prev_filled)
            if cum_filled > _ZERO:
                await self._apply_fill_and_notify(
                    order_id=order_id,
                    side=ord_row["side"],
                    cumulative_filled_shares=cum_filled,
                    fill_price=px,
                    fee_schedule=fs,
                    is_maker=is_maker,
                    is_final=True,
                    now_ts=self._clock.now_ts(),
                    protocol_version=infer_row_protocol_version(ord_row.get("protocol_version"), ord_row.get("token_id"), ord_row.get("counter_token_id")),
                )
                self._terminal_order_locks.add(order_id)
                return True
            ok = await self._ledger.cancel_order_atomic(
                order_id=order_id, reason=reason, now_ts=self._clock.now_ts()
            )
            if ok:
                self._terminal_order_locks.add(order_id)
            return ok

        # Preserve any previously recorded partial fills on cancel
        if prev_filled > _ZERO:
            px = _fallback_order_price(ord_row)
            await self._apply_fill_and_notify(
                order_id=order_id,
                side=ord_row["side"],
                cumulative_filled_shares=prev_filled,
                fill_price=px,
                fee_schedule=fs,
                is_maker=is_maker,
                is_final=True,
                now_ts=self._clock.now_ts(),
                protocol_version=infer_row_protocol_version(ord_row.get("protocol_version"), ord_row.get("token_id"), ord_row.get("counter_token_id")),
            )
            self._terminal_order_locks.add(order_id)
            return True

        ok = await self._ledger.cancel_order_atomic(
            order_id=order_id, reason=reason, now_ts=self._clock.now_ts()
        )
        if ok:
            self._terminal_order_locks.add(order_id)
        return ok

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
        for o in open_orders:
            order_id = o["order_id"]
            async with self._lock_order(order_id):
                fresh = await self._ledger.get_order(order_id)
                if fresh is None or fresh["state"] in TERMINAL_ORDER_STATES:
                    self._terminal_order_locks.add(order_id)
                    continue
                clob_id = fresh.get("clob_order_id")
                state = fresh["state"]
                # Do not blindly drop RECONCILING/SIGNED_PENDING orphans lacking clob_order_id;
                # CLOB /cancel-all only cancels resting orders, not instant-filled IOC/FOK orders.
                if not clob_id and state in ("SIGNED_PENDING", "RECONCILING") and self._gateway.is_ready:
                    continue

                prev_filled = Decimal(str(fresh.get("shares_filled") or "0"))
                matched_sz = _ZERO
                px = _fallback_order_price(fresh)
                fs = (fee_map or {}).get(fresh["market_id"], FeeSchedule())
                is_maker = bool(fresh.get("post_only"))
                if clob_id and self._gateway.is_ready:
                    lookup_state, remote = await self._lookup_order(clob_id)
                    if lookup_state == "ERROR":
                        if state != "RECONCILING":
                            await self._ledger.mark_order_submitted(
                                order_id=order_id,
                                new_state="RECONCILING",
                                error_msg="批量撤单后订单详情查询失败，转入对账防止漏单",
                                now_ts=self._clock.now_ts(),
                            )
                        continue
                    if remote is not None:
                        matched_sz = Decimal(str(remote.get("size_matched") or "0"))
                        px = _resolve_remote_price(remote, px)
                        remote_status = str(remote.get("status") or "").strip().lower()
                        if not _is_remote_terminal_status(remote_status):
                            if matched_sz > prev_filled:
                                await self._apply_fill_and_notify(
                                    order_id=order_id,
                                    side=fresh["side"],
                                    cumulative_filled_shares=matched_sz,
                                    fill_price=px,
                                    fee_schedule=fs,
                                    is_maker=is_maker,
                                    is_final=False,
                                    clob_order_id=clob_id,
                                    now_ts=self._clock.now_ts(),
                                    protocol_version=infer_row_protocol_version(fresh.get("protocol_version"), fresh.get("token_id"), fresh.get("counter_token_id")),
                                )
                            self.last_cancel_all_remote_ok = False
                            msg = (
                                f"[OMS] 批量撤单后远端订单 {order_id} (clob_id={clob_id}) 仍处于非终态 "
                                f"status={remote_status or '<empty>'}，保留本地活跃状态交由对账循环核验"
                            )
                            logger.warning(msg)
                            get_log_ring_buffer().add_event(
                                "WARNING", msg, city=fresh.get("city", ""), logger_name="OMS"
                            )
                            continue
                        if remote_status in _REMOTE_FILLED_STATUSES and matched_sz <= _ZERO:
                            matched_sz = Decimal(str(fresh["shares_requested"]))

                cum_filled = max(matched_sz, prev_filled)
                if cum_filled > _ZERO:
                    await self._apply_fill_and_notify(
                        order_id=order_id,
                        side=fresh["side"],
                        cumulative_filled_shares=cum_filled,
                        fill_price=px,
                        fee_schedule=fs,
                        is_maker=is_maker,
                        is_final=True,
                        now_ts=self._clock.now_ts(),
                        protocol_version=infer_row_protocol_version(fresh.get("protocol_version"), fresh.get("token_id"), fresh.get("counter_token_id")),
                    )
                    self._terminal_order_locks.add(order_id)
                    cancelled += 1
                else:
                    ok = await self._ledger.cancel_order_atomic(
                        order_id=order_id, reason="一键全部撤单", now_ts=self._clock.now_ts()
                    )
                    if ok:
                        self._terminal_order_locks.add(order_id)
                        cancelled += 1
        return cancelled
