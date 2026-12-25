"""Live SQLite WAL ledger with atomic pre-flight WAL and double-refund guards."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import aiosqlite

from ..domain.fees import FeeSchedule
from ..domain.models import OpenPositionView
from ..domain.orders import (
    OPEN_ORDER_STATES,
    OrderIntent,
    OrderState,
    assert_valid_transition,
)

_ZERO = Decimal("0")
_ONE = Decimal("1")
logger = logging.getLogger("AsyncLedger")


def infer_row_protocol_version(
    protocol_version: str | None,
    token_id: str | None = "",
    counter_token_id: str | None = "",
) -> str:
    """Return explicit 'v1'/'v2' if set, else infer from sequential Protocol V2 positionIds."""
    pv = str(protocol_version or "").strip().lower()
    if pv in ("v1", "v2"):
        return pv
    tok = str(token_id or "").strip()
    ctok = str(counter_token_id or "").strip()
    if tok.isdigit() and ctok.isdigit():
        return "v2" if abs(int(tok) - int(ctok)) == 1 else "v1"
    return ""


def is_v2_protocol_row(
    protocol_version: str | None,
    token_id: str | None = "",
    counter_token_id: str | None = "",
) -> bool:
    """Return True if a persisted order/position belongs to Protocol V2 (pUSD collateral)."""
    pv = str(protocol_version or "").strip().lower()
    if pv == "v2":
        return True
    if pv == "v1":
        return False
    tok = str(token_id or "").strip()
    ctok = str(counter_token_id or "").strip()
    return tok.isdigit() and ctok.isdigit() and abs(int(tok) - int(ctok)) == 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS account_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cash_usdc TEXT NOT NULL,
    reserved_usdc TEXT NOT NULL,
    realized_pnl_usdc TEXT NOT NULL,
    updated_ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    clob_order_id TEXT,
    order_hash TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    strategy_type TEXT NOT NULL,
    city TEXT NOT NULL,
    station_local_date TEXT NOT NULL,
    event_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    market_id TEXT NOT NULL,
    market_question TEXT NOT NULL,
    bucket_label TEXT NOT NULL,
    token_id TEXT NOT NULL,
    counter_token_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    side TEXT NOT NULL,
    order_kind TEXT NOT NULL,
    limit_price TEXT NOT NULL,
    amount_usdc TEXT NOT NULL,
    reserved_usdc TEXT NOT NULL,
    shares_requested TEXT NOT NULL,
    shares_filled TEXT NOT NULL,
    avg_fill_price TEXT NOT NULL,
    fee_usdc TEXT NOT NULL,
    state TEXT NOT NULL,
    neg_risk INTEGER NOT NULL,
    post_only INTEGER NOT NULL,
    chain_expiration_ts INTEGER NOT NULL,
    local_deadline_ts REAL NOT NULL,
    position_id TEXT,
    reason TEXT NOT NULL,
    error_msg TEXT NOT NULL,
    tick_size TEXT NOT NULL,
    min_order_size TEXT NOT NULL,
    protocol_version TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_state ON orders(state);
CREATE INDEX IF NOT EXISTS idx_orders_token ON orders(token_id);
CREATE INDEX IF NOT EXISTS idx_orders_city_date ON orders(station_local_date, city);

CREATE TABLE IF NOT EXISTS fills (
    fill_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(order_id),
    token_id TEXT NOT NULL,
    side TEXT NOT NULL,
    shares TEXT NOT NULL,
    price TEXT NOT NULL,
    usdc_amount TEXT NOT NULL,
    fee_usdc TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    position_id TEXT PRIMARY KEY,
    city TEXT NOT NULL,
    station_local_date TEXT NOT NULL,
    event_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    market_id TEXT NOT NULL,
    market_question TEXT NOT NULL,
    bucket_label TEXT NOT NULL,
    token_id TEXT NOT NULL,
    counter_token_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    shares TEXT NOT NULL,
    avg_entry_price TEXT NOT NULL,
    cost_basis_usdc TEXT NOT NULL,
    realized_pnl_usdc TEXT NOT NULL,
    status TEXT NOT NULL,
    neg_risk INTEGER NOT NULL,
    tick_size TEXT NOT NULL,
    min_order_size TEXT NOT NULL,
    protocol_version TEXT NOT NULL DEFAULT '',
    strategy_id TEXT NOT NULL,
    opened_ts REAL NOT NULL,
    closed_ts REAL
);

CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status);
CREATE INDEX IF NOT EXISTS idx_positions_token ON positions(token_id);

CREATE TABLE IF NOT EXISTS daily_city_spend (
    station_local_date TEXT NOT NULL,
    city TEXT NOT NULL,
    spent_usdc TEXT NOT NULL,
    PRIMARY KEY (station_local_date, city)
);
"""


class LedgerCorruptionError(RuntimeError):
    """Raised when live ledger fails SQLite integrity check."""


@dataclass(frozen=True)
class ReserveResult:
    accepted: bool
    order_id: str | None
    reason: str


def _d(val: Any) -> Decimal:
    return Decimal(str(val))


def _s(val: Decimal) -> str:
    return format(val, "f")


class AsyncLedger:
    """Single live SQLite WAL ledger (`data/live.db`)."""

    def __init__(self, *, db_path: Path):
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._read_conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    @property
    def is_initialized(self) -> bool:
        return self._conn is not None

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        existed = self.db_path.exists()
        conn = await aiosqlite.connect(self.db_path, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        read_conn: aiosqlite.Connection | None = None
        try:
            if existed:
                corrupted = False
                try:
                    async with conn.execute("PRAGMA integrity_check;") as cur:
                        row = await cur.fetchone()
                    if not row or str(row[0]).lower() != "ok":
                        corrupted = True
                except sqlite3.DatabaseError:
                    corrupted = True
                if corrupted:
                    await conn.close()
                    bak = self.db_path.with_suffix(f".corrupted_{int(time.time())}.bak")
                    shutil.move(str(self.db_path), str(bak))
                    raise LedgerCorruptionError(
                        f"Live ledger failed integrity check; quarantined to {bak}"
                    )

            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA busy_timeout=5000;")
            await conn.execute("PRAGMA foreign_keys=ON;")
            await conn.executescript(_SCHEMA_SQL)

            await conn.execute("BEGIN IMMEDIATE;")
            try:
                async with conn.execute("SELECT version FROM schema_migrations WHERE version = 1") as cur:
                    if await cur.fetchone() is None:
                        await conn.execute(
                            "INSERT INTO schema_migrations (version, applied_ts) VALUES (1, ?)",
                            (time.time(),),
                        )
                # Schema migration v2: persist protocol_version ('v1'/'v2') on orders & positions
                for tbl in ("orders", "positions"):
                    async with conn.execute(f"PRAGMA table_info({tbl})") as cur:
                        cols = {str(r["name"]) for r in await cur.fetchall()}
                    if "protocol_version" not in cols:
                        await conn.execute(
                            f"ALTER TABLE {tbl} ADD COLUMN protocol_version TEXT NOT NULL DEFAULT ''"
                        )
                async with conn.execute("SELECT version FROM schema_migrations WHERE version = 2") as cur:
                    if await cur.fetchone() is None:
                        await conn.execute(
                            "INSERT INTO schema_migrations (version, applied_ts) VALUES (2, ?)",
                            (time.time(),),
                        )
                async with conn.execute("SELECT id FROM account_state WHERE id = 1") as cur:
                    if await cur.fetchone() is None:
                        await conn.execute(
                            """
                            INSERT INTO account_state (id, cash_usdc, reserved_usdc, realized_pnl_usdc, updated_ts)
                            VALUES (1, '0', '0', '0', ?)
                            """,
                            (time.time(),),
                        )
                await conn.execute("COMMIT;")
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

            read_conn = await aiosqlite.connect(self.db_path, isolation_level=None)
            read_conn.row_factory = aiosqlite.Row
            await read_conn.execute("PRAGMA busy_timeout=5000;")
            await read_conn.execute("PRAGMA query_only=ON;")

            self._conn = conn
            self._read_conn = read_conn
        except Exception:
            if self._read_conn is None and read_conn is not None:
                try:
                    await read_conn.close()
                except Exception:
                    pass
            if self._conn is None:
                try:
                    await conn.close()
                except Exception:
                    pass
            raise

    async def close(self) -> None:
        async with self._write_lock:
            if self._read_conn is not None:
                try:
                    await self._read_conn.close()
                finally:
                    self._read_conn = None
            if self._conn is not None:
                try:
                    await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except Exception:
                    pass
                try:
                    await self._conn.close()
                finally:
                    self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Live ledger is not initialized")
        return self._conn

    def _require_read_conn(self) -> aiosqlite.Connection:
        if self._read_conn is None:
            raise RuntimeError("Live ledger read connection is not initialized")
        return self._read_conn

    async def get_account_summary(self) -> dict[str, str]:
        conn = self._require_read_conn()
        async with conn.execute("SELECT * FROM account_state WHERE id = 1") as cur:
            row = await cur.fetchone()
        assert row is not None
        return {
            "cash_usdc": row["cash_usdc"],
            "reserved_usdc": row["reserved_usdc"],
            "realized_pnl_usdc": row["realized_pnl_usdc"],
        }

    async def get_city_daily_spend(self, station_local_date: str, city: str) -> Decimal:
        conn = self._require_read_conn()
        async with conn.execute(
            "SELECT spent_usdc FROM daily_city_spend WHERE station_local_date = ? AND city = ?",
            (station_local_date, city),
        ) as cur:
            row = await cur.fetchone()
        return _d(row["spent_usdc"]) if row else _ZERO

    async def get_today_filled_spend_usdc(self, *, since_ts: float) -> Decimal:
        """Sum USDC + fee across BUY fills recorded at or after since_ts."""
        conn = self._require_read_conn()
        async with conn.execute(
            "SELECT usdc_amount, fee_usdc FROM fills WHERE side = 'BUY' AND ts >= ?",
            (float(since_ts),),
        ) as cur:
            rows = await cur.fetchall()
        total = _ZERO
        for r in rows:
            total += _d(r["usdc_amount"]) + _d(r["fee_usdc"])
        return total

    async def list_orders(
        self,
        *,
        states: tuple[OrderState, ...] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        conn = self._require_read_conn()
        if states:
            placeholders = ",".join("?" for _ in states)
            sql = f"SELECT * FROM orders WHERE state IN ({placeholders}) ORDER BY created_ts DESC LIMIT ?"
            params: tuple[Any, ...] = (*states, limit)
        else:
            sql = "SELECT * FROM orders ORDER BY created_ts DESC LIMIT ?"
            params = (limit,)
        async with conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_order(self, order_id: str) -> dict[str, Any] | None:
        conn = self._require_read_conn()
        async with conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def list_open_positions(self) -> list[OpenPositionView]:
        conn = self._require_read_conn()
        async with conn.execute(
            "SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_ts DESC"
        ) as cur:
            rows = await cur.fetchall()
        return [
            OpenPositionView(
                position_id=r["position_id"],
                city=r["city"],
                station_local_date=r["station_local_date"],
                event_id=r["event_id"],
                condition_id=r["condition_id"],
                market_id=r["market_id"],
                market_question=r["market_question"],
                bucket_label=r["bucket_label"],
                token_id=r["token_id"],
                counter_token_id=r["counter_token_id"],
                outcome=r["outcome"],
                shares=_d(r["shares"]),
                avg_entry_price=_d(r["avg_entry_price"]),
                cost_basis_usdc=_d(r["cost_basis_usdc"]),
                neg_risk=bool(r["neg_risk"]),
                tick_size=_d(r["tick_size"]),
                min_order_size=_d(r["min_order_size"]),
                strategy_id=r["strategy_id"],
                opened_ts=float(r["opened_ts"]),
                protocol_version=str(r["protocol_version"] or ""),
            )
            for r in rows
        ]

    async def list_positions(self, *, limit: int = 200) -> list[dict[str, Any]]:
        conn = self._require_read_conn()
        async with conn.execute(
            "SELECT * FROM positions ORDER BY opened_ts DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def list_fills(self, *, limit: int = 200) -> list[dict[str, Any]]:
        conn = self._require_read_conn()
        async with conn.execute(
            """
            SELECT f.*, o.city, o.bucket_label, o.outcome, o.strategy_id, o.strategy_type,
                   o.metadata_json AS order_metadata_json, o.station_local_date
            FROM fills f
            JOIN orders o ON f.order_id = o.order_id
            ORDER BY f.ts DESC
            LIMIT ?
            """,
            (limit,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def reserve_and_create_intent(
        self,
        *,
        intent: OrderIntent,
        order_hash: str,
        chain_expiration_ts: int,
        local_deadline_ts: float,
        city_daily_cap: Decimal,
        target_cap: Decimal,
        allow_multi_strategy_same_side: bool,
        allow_existing_position_topup: bool = False,
        wallet_cash_usdc: Decimal | None = None,
        wallet_cash_reader: Callable[[], Decimal | None] | None = None,
        wallet_pusd_usdc: Decimal | None = None,
        wallet_pusd_reader: Callable[[], Decimal | None] | None = None,
        now_ts: float | None = None,
    ) -> ReserveResult:
        """Atomically verify exposures/quotas, reserve capital, and write SIGNED_PENDING WAL."""
        conn = self._require_conn()
        ts = now_ts if now_ts is not None else time.time()
        order_id = f"ord_{uuid4().hex[:16]}"
        open_states_list = tuple(OPEN_ORDER_STATES)
        open_ph = ",".join("?" for _ in open_states_list)

        metadata_payload = dict(intent.metadata)
        if intent.strategy_name and not metadata_payload.get("strategy_name"):
            metadata_payload["strategy_name"] = intent.strategy_name
        proto_ver = str(metadata_payload.get("protocol_version") or "").strip().lower()
        if proto_ver not in ("v1", "v2"):
            ex_ver_meta = str(metadata_payload.get("exchange_version") or "").strip()
            if ex_ver_meta == "3":
                proto_ver = "v2"
            elif ex_ver_meta == "2":
                proto_ver = "v1"
            else:
                proto_ver = ""

        async with self._write_lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                # 1. Idempotency check
                async with conn.execute(
                    "SELECT order_id FROM orders WHERE idempotency_key = ?",
                    (intent.idempotency_key,),
                ) as cur:
                    if await cur.fetchone() is not None:
                        await conn.execute("ROLLBACK;")
                        return ReserveResult(False, None, "Duplicate idempotency_key")

                if intent.side == "BUY":
                    # 2. Global opposing-token mutual exclusion (YES vs NO never allowed simultaneously)
                    if intent.counter_token_id:
                        async with conn.execute(
                            "SELECT 1 FROM positions WHERE token_id = ? AND status = 'OPEN' LIMIT 1",
                            (intent.counter_token_id,),
                        ) as cur:
                            if await cur.fetchone() is not None:
                                await conn.execute("ROLLBACK;")
                                return ReserveResult(
                                    False, None, "Opposing outcome position already OPEN"
                                )
                        async with conn.execute(
                            f"SELECT 1 FROM orders WHERE token_id = ? AND side = 'BUY' AND state IN ({open_ph}) LIMIT 1",
                            (intent.counter_token_id, *open_states_list),
                        ) as cur:
                            if await cur.fetchone() is not None:
                                await conn.execute("ROLLBACK;")
                                return ReserveResult(
                                    False, None, "Opposing outcome BUY order already active"
                                )

                    # 3. Same-side deduplication
                    if allow_multi_strategy_same_side:
                        if not allow_existing_position_topup:
                            async with conn.execute(
                                "SELECT 1 FROM positions WHERE token_id = ? AND strategy_id = ? AND status = 'OPEN' LIMIT 1",
                                (intent.token_id, intent.strategy_id),
                            ) as cur:
                                if await cur.fetchone() is not None:
                                    await conn.execute("ROLLBACK;")
                                    return ReserveResult(
                                        False, None, "Strategy already holds OPEN position on token"
                                    )
                        async with conn.execute(
                            f"SELECT 1 FROM orders WHERE token_id = ? AND strategy_id = ? AND side = 'BUY' AND state IN ({open_ph}) LIMIT 1",
                            (intent.token_id, intent.strategy_id, *open_states_list),
                        ) as cur:
                            if await cur.fetchone() is not None:
                                await conn.execute("ROLLBACK;")
                                return ReserveResult(
                                    False, None, "Strategy already has active BUY order on token"
                                )
                    else:
                        if allow_existing_position_topup:
                            # Allow same-strategy partial-fill top-up only; still block other strategies' OPEN positions
                            async with conn.execute(
                                "SELECT 1 FROM positions WHERE token_id = ? AND strategy_id != ? AND status = 'OPEN' LIMIT 1",
                                (intent.token_id, intent.strategy_id),
                            ) as cur:
                                if await cur.fetchone() is not None:
                                    await conn.execute("ROLLBACK;")
                                    return ReserveResult(
                                        False, None, "Token already has OPEN position from another strategy"
                                    )
                        else:
                            async with conn.execute(
                                "SELECT 1 FROM positions WHERE token_id = ? AND status = 'OPEN' LIMIT 1",
                                (intent.token_id,),
                            ) as cur:
                                if await cur.fetchone() is not None:
                                    await conn.execute("ROLLBACK;")
                                    return ReserveResult(
                                        False, None, "Token already has OPEN position"
                                    )
                        async with conn.execute(
                            f"SELECT 1 FROM orders WHERE token_id = ? AND side = 'BUY' AND state IN ({open_ph}) LIMIT 1",
                            (intent.token_id, *open_states_list),
                        ) as cur:
                            if await cur.fetchone() is not None:
                                await conn.execute("ROLLBACK;")
                                return ReserveResult(
                                    False, None, "Token already has active BUY order"
                                )

                    # 4. City daily spend cap (strictly keyed by station_local_date!)
                    async with conn.execute(
                        "SELECT spent_usdc FROM daily_city_spend WHERE station_local_date = ? AND city = ?",
                        (intent.station_local_date, intent.city),
                    ) as cur:
                        row = await cur.fetchone()
                        city_spent = _d(row["spent_usdc"]) if row else _ZERO
                    if city_spent + intent.amount_usdc > city_daily_cap:
                        await conn.execute("ROLLBACK;")
                        return ReserveResult(
                            False,
                            None,
                            f"City daily cap exceeded ({city_spent}+{intent.amount_usdc} > {city_daily_cap})",
                        )

                    # 5. Target spend cap
                    target_spent = _ZERO
                    async with conn.execute(
                        "SELECT cost_basis_usdc FROM positions WHERE token_id = ? AND status = 'OPEN'",
                        (intent.token_id,),
                    ) as cur:
                        for r in await cur.fetchall():
                            target_spent += _d(r["cost_basis_usdc"])
                    async with conn.execute(
                        f"SELECT reserved_usdc FROM orders WHERE token_id = ? AND side = 'BUY' AND state IN ({open_ph})",
                        (intent.token_id, *open_states_list),
                    ) as cur:
                        for r in await cur.fetchall():
                            target_spent += _d(r["reserved_usdc"])
                    if target_spent + intent.amount_usdc > target_cap:
                        await conn.execute("ROLLBACK;")
                        return ReserveResult(
                            False,
                            None,
                            f"Target spend cap exceeded ({target_spent}+{intent.amount_usdc} > {target_cap})",
                        )

                    # 6. Balance & reservation
                    async with conn.execute("SELECT * FROM account_state WHERE id = 1") as cur:
                        acct = await cur.fetchone()
                    assert acct is not None
                    acct_reserved = _d(acct["reserved_usdc"])

                    if wallet_cash_reader is not None:
                        eff_wallet_cash = wallet_cash_reader()
                    else:
                        eff_wallet_cash = wallet_cash_usdc

                    if eff_wallet_cash is None:
                        await conn.execute("ROLLBACK;")
                        return ReserveResult(
                            False, None, "Live wallet USDC balance unavailable (Fail-Closed)"
                        )
                    available_live = eff_wallet_cash - acct_reserved
                    if available_live < intent.amount_usdc:
                        await conn.execute("ROLLBACK;")
                        return ReserveResult(
                            False,
                            None,
                            f"Insufficient unreserved live USDC ({available_live} < {intent.amount_usdc})",
                        )
                    if proto_ver == "v2" and (
                        wallet_pusd_reader is not None or wallet_pusd_usdc is not None
                    ):
                        eff_wallet_pusd = (
                            wallet_pusd_reader()
                            if wallet_pusd_reader is not None
                            else wallet_pusd_usdc
                        )
                        if eff_wallet_pusd is None:
                            await conn.execute("ROLLBACK;")
                            return ReserveResult(
                                False,
                                None,
                                "Live wallet pUSD balance unavailable (Fail-Closed)",
                            )
                        async with conn.execute(
                            f"SELECT reserved_usdc, protocol_version, token_id, counter_token_id FROM orders WHERE side = 'BUY' AND state IN ({open_ph})",
                            open_states_list,
                        ) as cur:
                            v2_reserved = sum(
                                (
                                    _d(r["reserved_usdc"])
                                    for r in await cur.fetchall()
                                    if is_v2_protocol_row(
                                        r["protocol_version"],
                                        r["token_id"],
                                        r["counter_token_id"],
                                    )
                                ),
                                _ZERO,
                            )
                        available_pusd = eff_wallet_pusd - v2_reserved
                        if available_pusd < intent.amount_usdc:
                            await conn.execute("ROLLBACK;")
                            return ReserveResult(
                                False,
                                None,
                                f"Insufficient unreserved live pUSD for Protocol V2 ({available_pusd} < {intent.amount_usdc})",
                            )
                    new_cash = eff_wallet_cash
                    new_reserved = acct_reserved + intent.amount_usdc

                    await conn.execute(
                        "UPDATE account_state SET cash_usdc = ?, reserved_usdc = ?, updated_ts = ? WHERE id = 1",
                        (_s(new_cash), _s(new_reserved), ts),
                    )
                    new_city_spent = city_spent + intent.amount_usdc
                    await conn.execute(
                        """
                        INSERT INTO daily_city_spend (station_local_date, city, spent_usdc)
                        VALUES (?, ?, ?)
                        ON CONFLICT(station_local_date, city) DO UPDATE SET spent_usdc = excluded.spent_usdc
                        """,
                        (intent.station_local_date, intent.city, _s(new_city_spent)),
                    )
                    reserved_for_order = intent.amount_usdc
                else:
                    # SELL intent: ensure sufficient open shares not already locked by pending SELL
                    if intent.position_id:
                        async with conn.execute(
                            "SELECT shares FROM positions WHERE position_id = ? AND status = 'OPEN'",
                            (intent.position_id,),
                        ) as cur:
                            pos_row = await cur.fetchone()
                        pos_held = _d(pos_row["shares"]) if pos_row is not None else _ZERO
                        async with conn.execute(
                            f"""
                            SELECT shares_requested, shares_filled FROM orders
                            WHERE token_id = ? AND side = 'SELL' AND state IN ({open_ph})
                              AND (position_id = ? OR position_id IS NULL)
                            """,
                            (intent.token_id, *open_states_list, intent.position_id),
                        ) as cur:
                            pos_locked = sum(
                                (
                                    max(_ZERO, _d(r["shares_requested"]) - _d(r["shares_filled"]))
                                    for r in await cur.fetchall()
                                ),
                                _ZERO,
                            )
                        if pos_held - pos_locked < intent.shares:
                            await conn.execute("ROLLBACK;")
                            return ReserveResult(
                                False,
                                None,
                                f"Insufficient unlocked shares on position {intent.position_id} ({pos_held - pos_locked} < {intent.shares})",
                            )

                    async with conn.execute(
                        "SELECT shares FROM positions WHERE token_id = ? AND status = 'OPEN'",
                        (intent.token_id,),
                    ) as cur:
                        total_held = sum((_d(r["shares"]) for r in await cur.fetchall()), _ZERO)
                    async with conn.execute(
                        f"SELECT shares_requested, shares_filled FROM orders WHERE token_id = ? AND side = 'SELL' AND state IN ({open_ph})",
                        (intent.token_id, *open_states_list),
                    ) as cur:
                        locked_sell = sum(
                            (
                                max(_ZERO, _d(r["shares_requested"]) - _d(r["shares_filled"]))
                                for r in await cur.fetchall()
                            ),
                            _ZERO,
                        )
                    if total_held - locked_sell < intent.shares:
                        await conn.execute("ROLLBACK;")
                        return ReserveResult(
                            False,
                            None,
                            f"Insufficient unlocked shares to sell ({total_held - locked_sell} < {intent.shares})",
                        )
                    reserved_for_order = _ZERO

                await conn.execute(
                    """
                    INSERT INTO orders (
                        order_id, idempotency_key, clob_order_id, order_hash,
                        strategy_id, strategy_type, city, station_local_date,
                        event_id, condition_id, market_id, market_question, bucket_label,
                        token_id, counter_token_id, outcome, side, order_kind,
                        limit_price, amount_usdc, reserved_usdc,
                        shares_requested, shares_filled, avg_fill_price, fee_usdc,
                        state, neg_risk, post_only, chain_expiration_ts, local_deadline_ts,
                        position_id, reason, error_msg, tick_size, min_order_size,
                        protocol_version, metadata_json, created_ts, updated_ts
                    ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0', '0', '0',
                              'SIGNED_PENDING', ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order_id,
                        intent.idempotency_key,
                        order_hash,
                        intent.strategy_id,
                        intent.strategy_type,
                        intent.city,
                        intent.station_local_date,
                        intent.event_id,
                        intent.condition_id,
                        intent.market_id,
                        intent.market_question,
                        intent.bucket_label,
                        intent.token_id,
                        intent.counter_token_id,
                        intent.outcome,
                        intent.side,
                        intent.order_kind,
                        _s(intent.limit_price),
                        _s(intent.amount_usdc),
                        _s(reserved_for_order),
                        _s(intent.shares),
                        1 if intent.neg_risk else 0,
                        1 if intent.post_only else 0,
                        chain_expiration_ts,
                        local_deadline_ts,
                        intent.position_id,
                        intent.reason,
                        _s(intent.tick_size),
                        _s(intent.min_order_size),
                        proto_ver,
                        json.dumps(metadata_payload, ensure_ascii=False),
                        ts,
                        ts,
                    ),
                )
                await conn.execute("COMMIT;")
                return ReserveResult(True, order_id, "RESERVED_SIGNED_PENDING")
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    async def mark_order_submitted(
        self,
        *,
        order_id: str,
        new_state: OrderState,
        clob_order_id: str | None = None,
        error_msg: str = "",
        now_ts: float | None = None,
    ) -> None:
        conn = self._require_conn()
        ts = now_ts if now_ts is not None else time.time()
        async with self._write_lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                async with conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)) as cur:
                    row = await cur.fetchone()
                if row is None:
                    await conn.execute("ROLLBACK;")
                    return
                current_state: OrderState = row["state"]
                assert_valid_transition(current_state, new_state)

                reserved = _d(row["reserved_usdc"])
                release_reserved = new_state in ("FAILED_FINAL", "CANCELLED") and reserved > _ZERO

                await conn.execute(
                    """
                    UPDATE orders
                    SET state = ?,
                        clob_order_id = COALESCE(?, clob_order_id),
                        error_msg = ?,
                        reserved_usdc = ?,
                        updated_ts = ?
                    WHERE order_id = ?
                    """,
                    (
                        new_state,
                        clob_order_id,
                        error_msg,
                        "0" if release_reserved else row["reserved_usdc"],
                        ts,
                        order_id,
                    ),
                )

                if release_reserved and row["side"] == "BUY":
                    await self._release_buy_reservation_locked(
                        conn,
                        amount=reserved,
                        station_local_date=row["station_local_date"],
                        city=row["city"],
                        ts=ts,
                    )

                await conn.execute("COMMIT;")
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    async def _release_buy_reservation_locked(
        self,
        conn: aiosqlite.Connection,
        *,
        amount: Decimal,
        station_local_date: str,
        city: str,
        ts: float,
    ) -> None:
        if amount <= _ZERO:
            return
        async with conn.execute("SELECT * FROM account_state WHERE id = 1") as cur:
            acct = await cur.fetchone()
        assert acct is not None
        acct_reserved = _d(acct["reserved_usdc"])
        new_reserved = max(_ZERO, acct_reserved - amount)
        await conn.execute(
            "UPDATE account_state SET reserved_usdc = ?, updated_ts = ? WHERE id = 1",
            (_s(new_reserved), ts),
        )
        async with conn.execute(
            "SELECT spent_usdc FROM daily_city_spend WHERE station_local_date = ? AND city = ?",
            (station_local_date, city),
        ) as cur:
            row = await cur.fetchone()
        if row is not None:
            new_spent = max(_ZERO, _d(row["spent_usdc"]) - amount)
            await conn.execute(
                "UPDATE daily_city_spend SET spent_usdc = ? WHERE station_local_date = ? AND city = ?",
                (_s(new_spent), station_local_date, city),
            )

    async def apply_fill(
        self,
        *,
        order_id: str,
        cumulative_filled_shares: Decimal,
        fill_price: Decimal,
        fee_usdc: Decimal = _ZERO,
        fee_schedule: FeeSchedule | None = None,
        is_maker: bool = False,
        is_final: bool = True,
        clob_order_id: str | None = None,
        now_ts: float | None = None,
        on_committed: Callable[..., None] | None = None,
    ) -> Decimal:
        """Apply cumulative execution fill atomically & idempotently to order, fills, positions, and account state.

        Returns the actual incremental `delta_shares` booked in this transaction.
        """
        conn = self._require_conn()
        ts = now_ts if now_ts is not None else time.time()
        async with self._write_lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                async with conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)) as cur:
                    ord_row = await cur.fetchone()
                if ord_row is None:
                    await conn.execute("ROLLBACK;")
                    return _ZERO
                current_state: OrderState = ord_row["state"]
                if current_state in ("FILLED", "CANCELLED", "FAILED_FINAL"):
                    await conn.execute("ROLLBACK;")
                    return _ZERO

                target_state: OrderState = "FILLED" if is_final else "PARTIALLY_FILLED"
                assert_valid_transition(current_state, target_state)

                prev_shares = _d(ord_row["shares_filled"])
                prev_avg = _d(ord_row["avg_fill_price"])
                prev_fee = _d(ord_row["fee_usdc"])
                delta_shares = max(_ZERO, cumulative_filled_shares - prev_shares)

                fill_usdc = delta_shares * fill_price
                if delta_shares > _ZERO:
                    eff_fee = (
                        fee_schedule.total_fee_usdc(delta_shares, fill_price, is_maker=is_maker)
                        if fee_schedule is not None
                        else fee_usdc
                    )
                else:
                    eff_fee = _ZERO

                total_shares = prev_shares + delta_shares
                new_avg = (
                    ((prev_shares * prev_avg) + fill_usdc) / total_shares
                    if total_shares > _ZERO
                    else (prev_avg if prev_shares > _ZERO else fill_price)
                )
                total_fee = prev_fee + eff_fee

                if delta_shares > _ZERO:
                    await conn.execute(
                        """
                        INSERT INTO fills (fill_id, order_id, token_id, side, shares, price, usdc_amount, fee_usdc, ts)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            f"fill_{uuid4().hex[:14]}",
                            order_id,
                            ord_row["token_id"],
                            ord_row["side"],
                            _s(delta_shares),
                            _s(fill_price),
                            _s(fill_usdc),
                            _s(eff_fee),
                            ts,
                        ),
                    )

                reserved_rem = _d(ord_row["reserved_usdc"])
                actual_cost = _ZERO
                if ord_row["side"] == "BUY":
                    actual_cost = fill_usdc + eff_fee
                    consumed = min(reserved_rem, actual_cost) if delta_shares > _ZERO else _ZERO
                    reserved_after = reserved_rem - consumed
                    refund_unused = reserved_after if is_final else _ZERO
                    if is_final:
                        reserved_after = _ZERO

                    if consumed > _ZERO or refund_unused > _ZERO:
                        async with conn.execute("SELECT * FROM account_state WHERE id = 1") as cur:
                            acct = await cur.fetchone()
                        assert acct is not None
                        acct_reserved = _d(acct["reserved_usdc"])
                        new_acct_reserved = max(_ZERO, acct_reserved - consumed - refund_unused)
                        await conn.execute(
                            "UPDATE account_state SET reserved_usdc = ?, updated_ts = ? WHERE id = 1",
                            (_s(new_acct_reserved), ts),
                        )
                    if refund_unused > _ZERO:
                        async with conn.execute(
                            "SELECT spent_usdc FROM daily_city_spend WHERE station_local_date = ? AND city = ?",
                            (ord_row["station_local_date"], ord_row["city"]),
                        ) as cur:
                            s_row = await cur.fetchone()
                        if s_row is not None:
                            await conn.execute(
                                "UPDATE daily_city_spend SET spent_usdc = ? WHERE station_local_date = ? AND city = ?",
                                (
                                    _s(max(_ZERO, _d(s_row["spent_usdc"]) - refund_unused)),
                                    ord_row["station_local_date"],
                                    ord_row["city"],
                                ),
                            )

                    # Upsert open position
                    if delta_shares > _ZERO:
                        async with conn.execute(
                            "SELECT * FROM positions WHERE token_id = ? AND strategy_id = ? AND status = 'OPEN' LIMIT 1",
                            (ord_row["token_id"], ord_row["strategy_id"]),
                        ) as cur:
                            pos_row = await cur.fetchone()
                        if pos_row is None:
                            pos_id = f"pos_{uuid4().hex[:14]}"
                            ord_proto = str(ord_row["protocol_version"] or "")
                            await conn.execute(
                                """
                                INSERT INTO positions (
                                    position_id, city, station_local_date, event_id, condition_id,
                                    market_id, market_question, bucket_label, token_id, counter_token_id,
                                    outcome, shares, avg_entry_price, cost_basis_usdc, realized_pnl_usdc,
                                    status, neg_risk, tick_size, min_order_size, protocol_version,
                                    strategy_id, opened_ts, closed_ts
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0', 'OPEN', ?, ?, ?, ?, ?, ?, NULL)
                                """,
                                (
                                    pos_id,
                                    ord_row["city"],
                                    ord_row["station_local_date"],
                                    ord_row["event_id"],
                                    ord_row["condition_id"],
                                    ord_row["market_id"],
                                    ord_row["market_question"],
                                    ord_row["bucket_label"],
                                    ord_row["token_id"],
                                    ord_row["counter_token_id"],
                                    ord_row["outcome"],
                                    _s(delta_shares),
                                    _s(fill_price),
                                    _s(actual_cost),
                                    ord_row["neg_risk"],
                                    ord_row["tick_size"],
                                    ord_row["min_order_size"],
                                    ord_proto,
                                    ord_row["strategy_id"],
                                    ts,
                                ),
                            )
                        else:
                            old_sh = _d(pos_row["shares"])
                            old_cost = _d(pos_row["cost_basis_usdc"])
                            new_sh = old_sh + delta_shares
                            new_cost = old_cost + actual_cost
                            new_entry = new_cost / new_sh if new_sh > _ZERO else fill_price
                            merged_proto = str(pos_row["protocol_version"] or "") or str(
                                ord_row["protocol_version"] or ""
                            )
                            await conn.execute(
                                """
                                UPDATE positions
                                SET shares = ?, avg_entry_price = ?, cost_basis_usdc = ?, protocol_version = ?
                                WHERE position_id = ?
                                """,
                                (
                                    _s(new_sh),
                                    _s(new_entry),
                                    _s(new_cost),
                                    merged_proto,
                                    pos_row["position_id"],
                                ),
                            )
                else:
                    # SELL fill: reduce open position(s) & realize PnL
                    reserved_after = _ZERO
                    if delta_shares > _ZERO:
                        rem_to_close = delta_shares
                        total_realized = _ZERO
                        pos_id_hint = ord_row["position_id"]
                        if pos_id_hint:
                            async with conn.execute(
                                "SELECT * FROM positions WHERE position_id = ? AND status = 'OPEN'",
                                (pos_id_hint,),
                            ) as cur:
                                open_pos = list(await cur.fetchall())
                            async with conn.execute(
                                "SELECT * FROM positions WHERE token_id = ? AND status = 'OPEN' AND position_id != ? ORDER BY opened_ts ASC",
                                (ord_row["token_id"], pos_id_hint),
                            ) as cur:
                                spillover_pos = list(await cur.fetchall())
                        else:
                            async with conn.execute(
                                "SELECT * FROM positions WHERE token_id = ? AND status = 'OPEN' ORDER BY opened_ts ASC",
                                (ord_row["token_id"],),
                            ) as cur:
                                open_pos = list(await cur.fetchall())
                            spillover_pos = []

                        candidates = open_pos + spillover_pos
                        primary_count = len(open_pos)
                        for idx, p in enumerate(candidates):
                            if rem_to_close <= _ZERO:
                                break
                            if pos_id_hint and idx == primary_count:
                                logger.warning(
                                    "[Ledger] SELL order %s (position_id=%s) had %s remaining shares after primary position; spilling over FIFO on token %s",
                                    order_id,
                                    pos_id_hint,
                                    rem_to_close,
                                    ord_row["token_id"],
                                )
                            p_sh = _d(p["shares"])
                            p_cost = _d(p["cost_basis_usdc"])
                            take = min(p_sh, rem_to_close)
                            frac = (take / p_sh) if p_sh > _ZERO else _ONE
                            cost_slice = p_cost * frac
                            proceeds_slice = take * fill_price - (
                                eff_fee * (take / delta_shares) if delta_shares > _ZERO else _ZERO
                            )
                            pnl_slice = proceeds_slice - cost_slice
                            total_realized += pnl_slice

                            rem_sh = p_sh - take
                            rem_cost = max(_ZERO, p_cost - cost_slice)
                            new_pos_pnl = _d(p["realized_pnl_usdc"]) + pnl_slice
                            if rem_sh < Decimal("0.01"):
                                # Fold un-sellable <0.01 share dust remainder cleanly on close
                                if rem_cost > _ZERO:
                                    total_realized -= rem_cost
                                    new_pos_pnl -= rem_cost
                                await conn.execute(
                                    """
                                    UPDATE positions
                                    SET shares = '0', cost_basis_usdc = '0', realized_pnl_usdc = ?,
                                        status = 'CLOSED', closed_ts = ?
                                    WHERE position_id = ?
                                    """,
                                    (_s(new_pos_pnl), ts, p["position_id"]),
                                )
                            else:
                                await conn.execute(
                                    """
                                    UPDATE positions
                                    SET shares = ?, cost_basis_usdc = ?, realized_pnl_usdc = ?
                                    WHERE position_id = ?
                                    """,
                                    (_s(rem_sh), _s(rem_cost), _s(new_pos_pnl), p["position_id"]),
                                )
                            rem_to_close -= take

                        async with conn.execute("SELECT * FROM account_state WHERE id = 1") as cur:
                            acct = await cur.fetchone()
                        assert acct is not None
                        new_pnl = _d(acct["realized_pnl_usdc"]) + total_realized
                        await conn.execute(
                            "UPDATE account_state SET realized_pnl_usdc = ?, updated_ts = ? WHERE id = 1",
                            (_s(new_pnl), ts),
                        )

                await conn.execute(
                    """
                    UPDATE orders
                    SET state = ?,
                        clob_order_id = COALESCE(?, clob_order_id),
                        shares_filled = ?,
                        avg_fill_price = ?,
                        fee_usdc = ?,
                        reserved_usdc = ?,
                        updated_ts = ?
                    WHERE order_id = ?
                    """,
                    (
                        target_state,
                        clob_order_id,
                        _s(total_shares),
                        _s(new_avg),
                        _s(total_fee),
                        _s(reserved_after),
                        ts,
                        order_id,
                    ),
                )
                await conn.execute("COMMIT;")
                if (
                    on_committed is not None
                    and delta_shares > _ZERO
                    and ord_row["side"] == "BUY"
                    and actual_cost > _ZERO
                ):
                    if len(inspect.signature(on_committed).parameters) >= 2:
                        on_committed(
                            actual_cost,
                            infer_row_protocol_version(
                                ord_row["protocol_version"],
                                ord_row["token_id"],
                                ord_row["counter_token_id"],
                            ),
                        )
                    else:
                        on_committed(actual_cost)
                return delta_shares
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    async def cancel_order_atomic(
        self,
        *,
        order_id: str,
        reason: str = "Cancelled",
        now_ts: float | None = None,
    ) -> bool:
        """Conditionally transition open order -> CANCELLED; refund ONLY if rowcount == 1."""
        conn = self._require_conn()
        ts = now_ts if now_ts is not None else time.time()
        cancellable = ("SIGNED_PENDING", "LIVE_OPEN", "LIVE_DELAYED", "RECONCILING", "PARTIALLY_FILLED", "CANCEL_PENDING")
        ph = ",".join("?" for _ in cancellable)
        async with self._write_lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                async with conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)) as cur:
                    row = await cur.fetchone()
                if row is None:
                    await conn.execute("ROLLBACK;")
                    return False

                reserved = _d(row["reserved_usdc"])
                cur = await conn.execute(
                    f"""
                    UPDATE orders
                    SET state = 'CANCELLED', reserved_usdc = '0', error_msg = ?, updated_ts = ?
                    WHERE order_id = ? AND state IN ({ph})
                    """,
                    (reason, ts, order_id, *cancellable),
                )
                if cur.rowcount != 1:
                    await conn.execute("ROLLBACK;")
                    return False

                if row["side"] == "BUY" and reserved > _ZERO:
                    await self._release_buy_reservation_locked(
                        conn,
                        amount=reserved,
                        station_local_date=row["station_local_date"],
                        city=row["city"],
                        ts=ts,
                    )
                await conn.execute("COMMIT;")
                return True
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    async def settle_resolved_position(
        self,
        *,
        position_id: str,
        winning_outcome: Literal["YES", "NO"],
        now_ts: float | None = None,
    ) -> bool:
        conn = self._require_conn()
        ts = now_ts if now_ts is not None else time.time()
        async with self._write_lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                async with conn.execute(
                    "SELECT * FROM positions WHERE position_id = ? AND status = 'OPEN'",
                    (position_id,),
                ) as cur:
                    pos = await cur.fetchone()
                if pos is None:
                    await conn.execute("ROLLBACK;")
                    return False

                open_states_list = tuple(OPEN_ORDER_STATES)
                open_ph = ",".join("?" for _ in open_states_list)
                async with conn.execute(
                    f"SELECT 1 FROM orders WHERE token_id = ? AND side = 'SELL' AND state IN ({open_ph}) LIMIT 1",
                    (pos["token_id"], *open_states_list),
                ) as cur:
                    if await cur.fetchone() is not None:
                        await conn.execute("ROLLBACK;")
                        return False

                shares = _d(pos["shares"])
                cost = _d(pos["cost_basis_usdc"])
                won = pos["outcome"] == winning_outcome
                payout = shares if won else _ZERO
                pnl = payout - cost
                new_status = "REDEEMABLE" if won else "SETTLED"

                await conn.execute(
                    """
                    UPDATE positions
                    SET status = ?, realized_pnl_usdc = ?, closed_ts = ?
                    WHERE position_id = ?
                    """,
                    (new_status, _s(_d(pos["realized_pnl_usdc"]) + pnl), ts, position_id),
                )

                async with conn.execute("SELECT * FROM account_state WHERE id = 1") as cur:
                    acct = await cur.fetchone()
                assert acct is not None
                new_pnl = _d(acct["realized_pnl_usdc"]) + pnl
                await conn.execute(
                    "UPDATE account_state SET realized_pnl_usdc = ?, updated_ts = ? WHERE id = 1",
                    (_s(new_pnl), ts),
                )
                await conn.execute("COMMIT;")
                return True
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    async def close_dust_positions(
        self,
        *,
        threshold: Decimal = Decimal("0.01"),
        now_ts: float | None = None,
    ) -> int:
        """Close pre-existing OPEN dust positions (<0.01 shares) that cannot be quantized on CLOB."""
        conn = self._require_conn()
        ts = now_ts if now_ts is not None else time.time()
        async with self._write_lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                async with conn.execute("SELECT * FROM positions WHERE status = 'OPEN'") as cur:
                    rows = await cur.fetchall()
                closed_count = 0
                total_dust_cost = _ZERO
                for row in rows:
                    shares = _d(row["shares"])
                    if shares < threshold:
                        dust_cost = _d(row["cost_basis_usdc"])
                        new_pos_pnl = _d(row["realized_pnl_usdc"]) - dust_cost
                        total_dust_cost += dust_cost
                        await conn.execute(
                            """
                            UPDATE positions
                            SET shares = '0', cost_basis_usdc = '0', realized_pnl_usdc = ?,
                                status = 'CLOSED', closed_ts = ?
                            WHERE position_id = ?
                            """,
                            (_s(new_pos_pnl), ts, row["position_id"]),
                        )
                        closed_count += 1
                if total_dust_cost != _ZERO:
                    async with conn.execute("SELECT realized_pnl_usdc FROM account_state WHERE id = 1") as cur:
                        acct = await cur.fetchone()
                    assert acct is not None
                    new_acct_pnl = _d(acct["realized_pnl_usdc"]) - total_dust_cost
                    await conn.execute(
                        "UPDATE account_state SET realized_pnl_usdc = ?, updated_ts = ? WHERE id = 1",
                        (_s(new_acct_pnl), ts),
                    )
                await conn.execute("COMMIT;")
                return closed_count
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    async def backfill_protocol_versions(self, market_versions: dict[str, str]) -> int:
        """Backfill empty protocol_version on open positions & active orders from Gamma market map."""
        clean = {
            str(mid): str(pv).strip().lower()
            for mid, pv in market_versions.items()
            if mid and str(pv).strip().lower() in ("v1", "v2")
        }
        if not clean:
            return 0
        read_conn = self._require_read_conn()
        open_states_list = tuple(OPEN_ORDER_STATES)
        open_ph = ",".join("?" for _ in open_states_list)
        pos_updates: list[tuple[str, str]] = []
        ord_updates: list[tuple[str, str]] = []

        async with read_conn.execute(
            "SELECT position_id, market_id FROM positions WHERE status = 'OPEN' AND protocol_version = ''"
        ) as cur:
            for r in await cur.fetchall():
                pv = clean.get(str(r["market_id"]))
                if pv:
                    pos_updates.append((pv, str(r["position_id"])))

        async with read_conn.execute(
            f"SELECT order_id, market_id FROM orders WHERE protocol_version = '' AND state IN ({open_ph})",
            open_states_list,
        ) as cur:
            for r in await cur.fetchall():
                pv = clean.get(str(r["market_id"]))
                if pv:
                    ord_updates.append((pv, str(r["order_id"])))

        if not pos_updates and not ord_updates:
            return 0

        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                updated = 0
                for pv, pos_id in pos_updates:
                    cur = await conn.execute(
                        "UPDATE positions SET protocol_version = ? WHERE position_id = ? AND protocol_version = ''",
                        (pv, pos_id),
                    )
                    updated += max(0, cur.rowcount or 0)
                for pv, order_id in ord_updates:
                    cur = await conn.execute(
                        "UPDATE orders SET protocol_version = ? WHERE order_id = ? AND protocol_version = ''",
                        (pv, order_id),
                    )
                    updated += max(0, cur.rowcount or 0)
                await conn.execute("COMMIT;")
                return updated
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

    async def seed_open_position_for_test(self, pos: OpenPositionView) -> None:
        """Helper used by replay/integration tests to seed a position cleanly."""
        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                await conn.execute(
                    """
                    INSERT INTO positions (
                        position_id, city, station_local_date, event_id, condition_id,
                        market_id, market_question, bucket_label, token_id, counter_token_id,
                        outcome, shares, avg_entry_price, cost_basis_usdc, realized_pnl_usdc,
                        status, neg_risk, tick_size, min_order_size, protocol_version, strategy_id, opened_ts, closed_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0', 'OPEN', ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        pos.position_id,
                        pos.city,
                        pos.station_local_date,
                        pos.event_id,
                        pos.condition_id,
                        pos.market_id,
                        pos.market_question,
                        pos.bucket_label,
                        pos.token_id,
                        pos.counter_token_id,
                        pos.outcome,
                        _s(pos.shares),
                        _s(pos.avg_entry_price),
                        _s(pos.cost_basis_usdc),
                        1 if pos.neg_risk else 0,
                        _s(pos.tick_size),
                        _s(pos.min_order_size),
                        str(pos.protocol_version or ""),
                        pos.strategy_id,
                        pos.opened_ts,
                    ),
                )
                await conn.execute("COMMIT;")
            except Exception:
                await conn.execute("ROLLBACK;")
                raise
