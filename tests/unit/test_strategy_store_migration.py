"""Regression tests for legacy strategy payload migration (P0-1: dead low_temp_no configs)."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from weabot.persistence.strategy_store import (
    StrategyStore,
    default_strategies,
    repair_legacy_strategy_payload,
)
from weabot.strategies.models import StrategyConfig


def test_repair_only_touches_unsatisfiable_low_temp_no() -> None:
    dead = {"strategy_type": "low_temp_no", "min_price": "0.95", "max_price": "0.99"}
    repaired, notes = repair_legacy_strategy_payload(dict(dead))
    assert repaired["min_price"] == "0.001"
    assert repaired["max_price"] == "0.10"
    assert notes and "永不触发" in notes[0]

    ok = {
        "strategy_type": "low_temp_no",
        "min_price": "0.001",
        "max_price": "0.10",
        "no_max_price": "0.99",
    }
    untouched, no_notes = repair_legacy_strategy_payload(dict(ok))
    assert untouched == ok
    assert no_notes == []

    tail = {"strategy_type": "tail_market_taker", "min_price": "0.97", "max_price": "0.99"}
    tail_out, tail_notes = repair_legacy_strategy_payload(dict(tail))
    assert tail_out == tail
    assert tail_notes == []

    no_max = {
        "strategy_type": "low_temp_no",
        "min_price": "0.001",
        "max_price": "0.10",
        "no_max_price": "0.40",
    }
    fixed_no_max, no_max_notes = repair_legacy_strategy_payload(dict(no_max))
    assert fixed_no_max["no_max_price"] == "0.99"
    assert no_max_notes


def test_model_rejects_unsatisfiable_low_temp_no_band() -> None:
    with pytest.raises(ValidationError):
        StrategyConfig(name="Dead", strategy_type="low_temp_no")
    with pytest.raises(ValidationError):
        StrategyConfig(
            name="DeadMax",
            strategy_type="low_temp_no",
            min_price=Decimal("0.001"),
            max_price=Decimal("0.60"),
        )
    with pytest.raises(ValidationError):
        StrategyConfig(
            name="DeadNoMax",
            strategy_type="low_temp_no",
            min_price=Decimal("0.001"),
            max_price=Decimal("0.10"),
            no_max_price=Decimal("0.40"),
        )
    ok = StrategyConfig(
        name="Good",
        strategy_type="low_temp_no",
        min_price=Decimal("0.001"),
        max_price=Decimal("0.10"),
    )
    assert ok.no_max_price == Decimal("0.99")


def test_init_migrates_legacy_row_and_backfills_disabled_defaults(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "strategies.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Hand-seed a legacy row exactly like the shipped 2026-12-05 strategies.db payload
    legacy = {
        "id": "strat_low_temp_no_default",
        "name": "NOAA Low-Temp NO Eliminator",
        "strategy_type": "low_temp_no",
        "enabled": True,
        "market_category": "lowest",
        "order_amount_usdc": "5",
        "min_price": "0.95",
        "max_price": "0.99",
        "max_spread": "0.02",
        "min_ask_depth_usdc": "5",
        "min_net_ev_per_usdc": "0.002",
        "sustain_seconds": 300,
        "taker_order_type": "IOC",
    }
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE strategies (id TEXT PRIMARY KEY, payload TEXT NOT NULL, updated_ts REAL NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "INSERT INTO strategies (id, payload) VALUES (?, ?)",
        (legacy["id"], json.dumps(legacy)),
    )
    conn.commit()
    conn.close()

    async def _run() -> list[StrategyConfig]:
        store = StrategyStore(db_path)
        await store.init()
        try:
            return await store.list_all()
        finally:
            await store.close()

    import asyncio

    items = asyncio.run(_run())
    by_id = {s.id: s for s in items}

    migrated = by_id["strat_low_temp_no_default"]
    assert migrated.min_price == Decimal("0.001")
    assert migrated.max_price == Decimal("0.10")
    assert migrated.no_max_price == Decimal("0.99")
    assert migrated.enabled is True  # migration never touches the enabled flag

    # Missing disabled defaults are back-filled; the enabled tail taker is NOT re-added
    assert "strat_high_elim_no_default" in by_id
    assert by_id["strat_high_elim_no_default"].enabled is False
    assert "strat_tail_taker_default" not in by_id

    shipped_ids = {s.id for s in default_strategies()}
    assert shipped_ids <= set(by_id) | {"strat_tail_taker_default"}
