"""Unit tests for L2OrderBook incremental updates, binary mirroring, and Polymarket fees."""

from decimal import Decimal

from weabot.domain.fees import FeeSchedule
from weabot.domain.orderbook import OrderBookHub
from weabot.domain.orders import quantize_price_to_tick


def test_l2_orderbook_ignores_deep_decoy_bid_and_deletes_zero_size() -> None:
    hub = OrderBookHub()
    hub.register_pair("yes_1", "no_1")
    yb = hub.get_or_create("yes_1")
    yb.apply_snapshot(
        bids=[(Decimal("0.97"), Decimal("20")), (Decimal("0.95"), Decimal("30"))],
        asks=[(Decimal("0.98"), Decimal("25"))],
        ts=100.0,
    )
    # Deep decoy bid at 0.20 must NOT overwrite real best_bid 0.97!
    yb.apply_price_changes([("BUY", Decimal("0.20"), Decimal("500"))], ts=101.0)
    top = hub.top_of_book("yes_1")
    assert top is not None
    assert top.best_bid == Decimal("0.97")
    assert top.best_ask == Decimal("0.98")

    # Size 0 removes level 0.97 -> best_bid falls back to 0.95
    yb.apply_price_changes([("BUY", Decimal("0.97"), Decimal("0"))], ts=102.0)
    top2 = hub.top_of_book("yes_1")
    assert top2 is not None
    assert top2.best_bid == Decimal("0.95")


def test_binary_mirror_synthesizes_no_bid_from_yes_ask() -> None:
    hub = OrderBookHub()
    hub.register_pair("yes_1", "no_1")
    hub.get_or_create("yes_1").apply_snapshot(
        bids=[(Decimal("0.001"), Decimal("100"))],
        asks=[(Decimal("0.002"), Decimal("50"))],
        ts=100.0,
    )
    hub.get_or_create("no_1").apply_snapshot(
        bids=[],
        asks=[],
        ts=100.0,
    )
    no_top = hub.top_of_book("no_1")
    assert no_top is not None
    # Mirror from YES best_ask 0.002 -> NO best_bid 0.998!
    assert no_top.best_bid == Decimal("0.998")
    assert no_top.best_bid_size == Decimal("50")


def test_weather_fees_and_001_tick_precision() -> None:
    sched = FeeSchedule(
        fees_enabled=True,
        fee_type="weather_fees",
        rate=Decimal("0.05"),
        exponent=1,
        taker_only=True,
    )
    # Maker pays 0 when takerOnly=True
    assert sched.fee_per_share(Decimal("0.98"), is_maker=True) == Decimal("0")
    # Taker pays 0.05 * 0.98 * 0.02 = 0.00098 per share
    taker_fee = sched.fee_per_share(Decimal("0.98"), is_maker=False)
    assert taker_fee == Decimal("0.00098")
    # Net EV on 0.99 win_prob at 0.985 taker vs 0.993 tick
    ev = sched.net_ev_per_usdc(win_prob=Decimal("0.995"), fill_price=Decimal("0.985"), is_maker=False)
    assert ev > Decimal("0")
    # 0.001 tick allows 0.993 without clamping to 0.99
    assert quantize_price_to_tick(Decimal("0.993"), Decimal("0.001")) == Decimal("0.993")
