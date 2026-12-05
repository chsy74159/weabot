"""SQLite WAL repository for operator-configured strategies."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiosqlite

from ..strategies.models import StrategyConfig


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
            min_price="0.001",
            max_price="0.10",
            min_spread="0.0",
            max_spread="0.02",
            min_ask_depth_usdc="5",
            min_bid_depth_usdc="5",
            no_max_price="0.99",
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
            min_price="0.001",
            max_price="0.10",
            min_spread="0.0",
            max_spread="0.02",
            min_ask_depth_usdc="5",
            min_bid_depth_usdc="5",
            no_max_price="0.99",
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
    ]


class StrategyStore:
    """Async SQLite store for StrategyConfig items (shared across modes)."""

    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._lock = asyncio.Lock()
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._db_path)
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS strategies (
                id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_ts REAL NOT NULL DEFAULT (unixepoch('now'))
            )
            """
        )
        await self._conn.commit()
        existing = await self.list_all()
        if not existing:
            for s in default_strategies():
                await self.upsert(s)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def list_all(self) -> list[StrategyConfig]:
        assert self._conn is not None
        async with self._conn.execute("SELECT payload FROM strategies ORDER BY rowid ASC") as cur:
            rows = await cur.fetchall()
        return [StrategyConfig.model_validate(json.loads(r[0])) for r in rows]

    async def get(self, strategy_id: str) -> StrategyConfig | None:
        assert self._conn is not None
        async with self._conn.execute(
            "SELECT payload FROM strategies WHERE id = ?", (strategy_id,)
        ) as cur:
            row = await cur.fetchone()
        return StrategyConfig.model_validate(json.loads(row[0])) if row else None

    async def upsert(self, strategy: StrategyConfig) -> StrategyConfig:
        assert self._conn is not None
        payload = strategy.model_dump_json()
        async with self._lock:
            await self._conn.execute(
                """
                INSERT INTO strategies (id, payload, updated_ts)
                VALUES (?, ?, unixepoch('now'))
                ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, updated_ts = excluded.updated_ts
                """,
                (strategy.id, payload),
            )
            await self._conn.commit()
        return strategy

    async def delete(self, strategy_id: str) -> bool:
        assert self._conn is not None
        async with self._lock:
            cur = await self._conn.execute("DELETE FROM strategies WHERE id = ?", (strategy_id,))
            await self._conn.commit()
            return cur.rowcount > 0
