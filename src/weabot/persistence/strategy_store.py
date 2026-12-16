"""SQLite WAL repository for operator-configured strategies."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import aiosqlite

from ..strategies.models import StrategyConfig

logger = logging.getLogger("StrategyStore")

# Elimination-tier Buy NO filters on the YES ask and hard-requires ask < 0.50.
_LOW_TEMP_NO_YES_ASK_CEILING = Decimal("0.50")
_LOW_TEMP_NO_MIN_PRICE = "0.001"
_LOW_TEMP_NO_MAX_PRICE = "0.10"
_LOW_TEMP_NO_MAX_NO_PRICE = "0.99"


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def repair_legacy_strategy_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Repair persisted low_temp_no payloads whose price band can never trigger.

    Runs on raw JSON before StrategyConfig validation so a legacy row can never crash startup.
    Only touches `low_temp_no` rows whose band is provably unsatisfiable; everything else is untouched.
    """
    if payload.get("strategy_type") != "low_temp_no":
        return payload, []

    notes: list[str] = []
    min_p = _decimal_or_none(payload.get("min_price"))
    max_p = _decimal_or_none(payload.get("max_price"))
    no_max = _decimal_or_none(payload.get("no_max_price"))
    ceiling = _LOW_TEMP_NO_YES_ASK_CEILING

    if (
        min_p is None
        or max_p is None
        or min_p > max_p
        or min_p >= ceiling
        or max_p > ceiling
    ):
        old = f"[{payload.get('min_price')}, {payload.get('max_price')}]"
        payload["min_price"] = _LOW_TEMP_NO_MIN_PRICE
        payload["max_price"] = _LOW_TEMP_NO_MAX_PRICE
        notes.append(
            f"YES 卖一区间 {old} 与硬性要求 <{ceiling} 冲突，策略永不触发 -> 修正为 "
            f"[{_LOW_TEMP_NO_MIN_PRICE}, {_LOW_TEMP_NO_MAX_PRICE}]"
        )

    if no_max is None or no_max < ceiling:
        old_no = payload.get("no_max_price")
        payload["no_max_price"] = _LOW_TEMP_NO_MAX_NO_PRICE
        notes.append(f"no_max_price={old_no} < {ceiling}，策略永不触发 -> 修正为 {_LOW_TEMP_NO_MAX_NO_PRICE}")

    return payload, notes


def default_strategies() -> list[StrategyConfig]:
    return [
        StrategyConfig(
            id="strat_tail_taker_default",
            name="高温尾盘市价吃单 (默认)",
            strategy_type="tail_market_taker",
            enabled=True,
            market_category="highest",
            order_size_mode="usdc",
            order_amount_usdc="5",
            min_price="0.97",
            max_price="0.99",
            min_spread="0.0",
            max_spread="0.02",
            min_ask_depth_usdc="5",
            min_bid_depth_usdc="5",
            min_net_ev_per_usdc="0",
            sustain_seconds=300,
            duty_cycle_ratio="0.95",
            taker_order_type="IOC",
        ),
        StrategyConfig(
            id="strat_tail_maker_default",
            name="高温尾盘限价挂单 (Maker)",
            strategy_type="tail_limit_maker",
            enabled=False,
            market_category="highest",
            order_size_mode="usdc",
            order_amount_usdc="5",
            min_price="0.95",
            max_price="0.985",
            max_limit_price="0.985",
            min_spread="0.001",
            max_spread="0.02",
            min_bid_depth_usdc="5",
            min_net_ev_per_usdc="0",
            sustain_seconds=10,
            tick_step_mode="auto",
            strict_maker=True,
            post_only=True,
            limit_timeout_seconds=60,
            cancel_on_invalidation=True,
            min_bid2_price_enabled=True,
            min_bid2_price="0.85",
            reprice_policy="cancel_and_cooldown",
        ),
        StrategyConfig(
            id="strat_high_elim_no_default",
            name="高温排除档买 NO (最低温档)",
            strategy_type="low_temp_no",
            enabled=False,
            market_category="highest",
            order_size_mode="usdc",
            order_amount_usdc="5",
            min_price=_LOW_TEMP_NO_MIN_PRICE,
            max_price=_LOW_TEMP_NO_MAX_PRICE,
            min_spread="0.0",
            max_spread="0.02",
            min_ask_depth_usdc="5",
            min_bid_depth_usdc="5",
            no_max_price=_LOW_TEMP_NO_MAX_NO_PRICE,
            min_net_ev_per_usdc="0",
            sustain_seconds=60,
            taker_order_type="IOC",
        ),
        StrategyConfig(
            id="strat_low_temp_no_default",
            name="低温排除档买 NO (最高温档)",
            strategy_type="low_temp_no",
            enabled=False,
            market_category="lowest",
            order_size_mode="usdc",
            order_amount_usdc="5",
            min_price=_LOW_TEMP_NO_MIN_PRICE,
            max_price=_LOW_TEMP_NO_MAX_PRICE,
            min_spread="0.0",
            max_spread="0.02",
            min_ask_depth_usdc="5",
            min_bid_depth_usdc="5",
            no_max_price=_LOW_TEMP_NO_MAX_NO_PRICE,
            min_net_ev_per_usdc="0",
            sustain_seconds=60,
            taker_order_type="IOC",
        ),
        StrategyConfig(
            id="strat_flash_default",
            name="迅捷标准平衡 (闪崩买NO)",
            strategy_type="flash_dislocation",
            enabled=False,
            market_category="highest",
            order_size_mode="usdc",
            order_amount_usdc="5",
            min_price="0.01",
            max_price="0.99",
            max_spread="0.10",
            min_ask_depth_usdc="5",
            min_net_ev_per_usdc="0",
            sustain_seconds=0,
            taker_order_type="IOC",
            fast_trigger_price="0.80",
            fast_max_price_release="0.99",
            fast_timeout_release_seconds=300,
            flash_window_seconds=1.0,
            flash_drop_threshold="0.50",
            flash_target_side="BUY_NO",
            fast_no_max_price="0.40",
        ),
        StrategyConfig(
            id="strat_high_reversal_default",
            name="高温高价反转猎杀 (A型向上突破)",
            strategy_type="high_temp_reversal",
            enabled=False,
            observe_only=True,
            market_category="highest",
            order_size_mode="usdc",
            order_amount_usdc="2",
            min_price="0.02",
            max_price="0.22",
            min_spread="0.0",
            max_spread="0.04",
            min_ask_depth_usdc="5",
            min_bid_depth_usdc="2",
            min_net_ev_per_usdc="0.15",
            sustain_seconds=30,
            duty_cycle_ratio="0.90",
            taker_order_type="IOC",
            reversal_target_mode="buy_consensus_no",
            reversal_min_score=45,
            reversal_consensus_min_bid="0.80",
            reversal_consensus_max_bid="0.96",
            reversal_min_entry_price="0.02",
            reversal_max_entry_price="0.22",
            reversal_hard_max_gap_c="2.2",
            reversal_peak_buffer_hours="0.5",
            reversal_auto_exit_enabled=True,
            reversal_take_profit_multiple="2.5",
            reversal_time_stop_hours="1.0",
        ),
    ]


class StrategyStore:
    """Async SQLite store for StrategyConfig items (shared across modes)."""

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._lock = asyncio.Lock()
        self._conn: aiosqlite.Connection | None = None
        self._read_conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._db_path)
        read_conn: aiosqlite.Connection | None = None
        try:
            await conn.execute("PRAGMA journal_mode=WAL;")
            await conn.execute("PRAGMA busy_timeout=5000;")
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS strategies (
                    id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_ts REAL NOT NULL DEFAULT (unixepoch('now'))
                )
                """
            )
            await conn.commit()

            read_conn = await aiosqlite.connect(self._db_path)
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

        await self._migrate_legacy_payloads()
        existing = await self.list_all()
        if not existing:
            for s in default_strategies():
                await self.upsert(s)
        else:
            await self._backfill_missing_defaults()

    async def _migrate_legacy_payloads(self) -> None:
        """Repair persisted rows that would otherwise fail validation or never trigger."""
        conn = self._require_conn()
        async with conn.execute("SELECT id, payload FROM strategies") as cur:
            rows = await cur.fetchall()

        for strategy_id, raw in rows:
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            repaired, notes = repair_legacy_strategy_payload(dict(payload))
            if not notes:
                continue
            await conn.execute(
                "UPDATE strategies SET payload = ?, updated_ts = unixepoch('now') WHERE id = ?",
                (json.dumps(repaired, ensure_ascii=False), strategy_id),
            )
            logger.warning("[策略迁移] %s: %s", strategy_id, "; ".join(notes))
        await conn.commit()

    async def _backfill_missing_defaults(self) -> None:
        """Add shipped defaults that are absent, without re-adding or re-enabling anything.

        Only disabled defaults are back-filled, so an operator-deleted or deliberately
        disabled entry never turns trading back on by itself.
        """
        conn = self._require_conn()
        async with conn.execute("SELECT id FROM strategies") as cur:
            existing_ids = {row[0] for row in await cur.fetchall()}

        inserted: list[str] = []
        for s in default_strategies():
            if s.id in existing_ids or s.enabled:
                continue
            await self._upsert_unlocked(conn, s)
            inserted.append(s.id)
        if inserted:
            logger.info("[策略迁移] 补齐缺失的默认策略（均为未启用）: %s", ", ".join(inserted))

    async def close(self) -> None:
        async with self._lock:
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
            raise RuntimeError("StrategyStore write connection is not initialized")
        return self._conn

    def _require_read_conn(self) -> aiosqlite.Connection:
        if self._read_conn is None:
            raise RuntimeError("StrategyStore read connection is not initialized")
        return self._read_conn

    async def list_all(self) -> list[StrategyConfig]:
        conn = self._require_read_conn()
        async with conn.execute("SELECT payload FROM strategies ORDER BY rowid ASC") as cur:
            rows = await cur.fetchall()
        return [StrategyConfig.model_validate(json.loads(r[0])) for r in rows]

    async def get(self, strategy_id: str) -> StrategyConfig | None:
        conn = self._require_read_conn()
        async with conn.execute(
            "SELECT payload FROM strategies WHERE id = ?", (strategy_id,)
        ) as cur:
            row = await cur.fetchone()
        return StrategyConfig.model_validate(json.loads(row[0])) if row else None

    async def _get_unlocked(
        self, conn: aiosqlite.Connection, strategy_id: str
    ) -> StrategyConfig | None:
        async with conn.execute(
            "SELECT payload FROM strategies WHERE id = ?", (strategy_id,)
        ) as cur:
            row = await cur.fetchone()
        return StrategyConfig.model_validate(json.loads(row[0])) if row else None

    async def _upsert_unlocked(
        self, conn: aiosqlite.Connection, strategy: StrategyConfig
    ) -> StrategyConfig:
        payload = strategy.model_dump_json()
        await conn.execute(
            """
            INSERT INTO strategies (id, payload, updated_ts)
            VALUES (?, ?, unixepoch('now'))
            ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, updated_ts = excluded.updated_ts
            """,
            (strategy.id, payload),
        )
        await conn.commit()
        return strategy

    async def upsert(self, strategy: StrategyConfig) -> StrategyConfig:
        async with self._lock:
            conn = self._require_conn()
            return await self._upsert_unlocked(conn, strategy)

    async def update_by_id(
        self,
        strategy_id: str,
        mutator: Callable[[StrategyConfig], StrategyConfig],
    ) -> StrategyConfig | None:
        """Atomically read, mutate, and persist a strategy under the store write lock."""
        async with self._lock:
            conn = self._require_conn()
            existing = await self._get_unlocked(conn, strategy_id)
            if existing is None:
                return None
            updated = mutator(existing)
            return await self._upsert_unlocked(conn, updated)

    async def toggle_by_id(self, strategy_id: str) -> StrategyConfig | None:
        """Atomically flip a strategy's enabled flag under the store write lock."""
        return await self.update_by_id(
            strategy_id,
            lambda existing: existing.model_copy(update={"enabled": not existing.enabled}),
        )

    async def delete(self, strategy_id: str) -> bool:
        async with self._lock:
            conn = self._require_conn()
            cur = await conn.execute("DELETE FROM strategies WHERE id = ?", (strategy_id,))
            await conn.commit()
            return cur.rowcount > 0
