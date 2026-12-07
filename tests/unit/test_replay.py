"""Tests for the replay system: data loading, replay source, event application."""

from decimal import Decimal
from pathlib import Path

import pytest

from market_simulator.core.types import TradeType
from market_simulator.replay.data_loader import (
    auto_load,
    load_candles_csv,
    load_order_book_diffs_csv,
    load_order_book_diffs_parquet,
    load_order_book_snapshots_csv,
    load_trades_csv,
)
from market_simulator.replay.data_types import ReplayEvent, ReplayEventType
from market_simulator.replay.replay_source import ReplayDataSource, apply_replay_event
from market_simulator.simulator.order_book import SimulatedOrderBook

# ---------------------------------------------------------------------------
# Fixtures: temporary CSV files
# ---------------------------------------------------------------------------


@pytest.fixture
def trades_csv(tmp_path) -> Path:
    p = tmp_path / "trades.csv"
    p.write_text(
        "timestamp,trading_pair,trade_id,price,amount,is_buyer_maker\n"
        "1000.0,BTC-USDT,t1,50100,0.5,false\n"
        "1001.0,BTC-USDT,t2,50050,1.0,true\n"
        "1002.0,BTC-USDT,t3,50200,0.2,false\n"
    )
    return p


@pytest.fixture
def candles_csv(tmp_path) -> Path:
    p = tmp_path / "candles.csv"
    p.write_text(
        "timestamp,trading_pair,open,high,low,close,volume,interval\n"
        "1000.0,BTC-USDT,50000,50500,49800,50100,100.5,1m\n"
        "1060.0,BTC-USDT,50100,50300,49900,50200,80.2,1m\n"
    )
    return p


@pytest.fixture
def order_book_csv(tmp_path) -> Path:
    p = tmp_path / "order_book.csv"
    p.write_text(
        "timestamp,trading_pair,side,price,quantity\n"
        "1000.0,BTC-USDT,bid,50000,1.0\n"
        "1000.0,BTC-USDT,bid,49900,2.0\n"
        "1000.0,BTC-USDT,ask,50100,1.0\n"
        "1000.0,BTC-USDT,ask,50200,2.0\n"
        "1060.0,BTC-USDT,bid,50050,1.5\n"
        "1060.0,BTC-USDT,ask,50150,1.5\n"
    )
    return p


# ---------------------------------------------------------------------------
# Data loader tests
# ---------------------------------------------------------------------------


class TestLoadTradesCsv:
    def test_load(self, trades_csv):
        trades = load_trades_csv(trades_csv)
        assert len(trades) == 3
        assert trades[0]["price"] == Decimal("50100")
        assert trades[0]["timestamp"] == 1000.0
        assert trades[0]["is_buyer_maker"] is False

    def test_sorted_by_timestamp(self, trades_csv):
        trades = load_trades_csv(trades_csv)
        timestamps = [t["timestamp"] for t in trades]
        assert timestamps == sorted(timestamps)

    def test_override_trading_pair(self, trades_csv):
        trades = load_trades_csv(trades_csv, trading_pair="ETH-USDT")
        assert all(t["trading_pair"] == "ETH-USDT" for t in trades)


class TestLoadCandlesCsv:
    def test_load(self, candles_csv):
        candles = load_candles_csv(candles_csv)
        assert len(candles) == 2
        assert candles[0]["open"] == Decimal("50000")
        assert candles[0]["close"] == Decimal("50100")
        assert candles[0]["interval"] == "1m"

    def test_sorted(self, candles_csv):
        candles = load_candles_csv(candles_csv)
        assert candles[0]["timestamp"] < candles[1]["timestamp"]


class TestLoadOrderBookSnapshotsCsv:
    def test_load(self, order_book_csv):
        snapshots = load_order_book_snapshots_csv(order_book_csv)
        assert len(snapshots) == 2

        # First snapshot at t=1000
        s0 = snapshots[0]
        assert s0["timestamp"] == 1000.0
        assert len(s0["bids"]) == 2
        assert len(s0["asks"]) == 2
        assert s0["bids"][0] == (Decimal("50000"), Decimal("1.0"))

        # Second snapshot at t=1060
        s1 = snapshots[1]
        assert len(s1["bids"]) == 1
        assert len(s1["asks"]) == 1


class TestAutoLoad:
    def test_auto_detect_csv_trades(self, trades_csv):
        data = auto_load(trades_csv, "trades")
        assert len(data) == 3

    def test_auto_detect_csv_candles(self, candles_csv):
        data = auto_load(candles_csv, "candles")
        assert len(data) == 2

    def test_unknown_format_raises(self, tmp_path):
        p = tmp_path / "data.xyz"
        p.write_text("dummy")
        with pytest.raises(ValueError, match="No loader"):
            auto_load(p, "trades")

    def test_auto_detect_csv_order_book_diffs(self, diffs_csv):
        data = auto_load(diffs_csv, "order_book_diffs", trading_pair="BTC-USDT")
        assert len(data) == 2
        assert data[0]["trading_pair"] == "BTC-USDT"


DIFFS_CSV = (
    "timestamp,trading_pair,side,price,quantity\n"
    "1000.0,BTC-USDT,bid,50000,1.5\n"
    "1000.0,BTC-USDT,ask,50100,0\n"
    "1001.0,BTC-USDT,buy,49900,2\n"
)


@pytest.fixture
def diffs_csv(tmp_path) -> Path:
    p = tmp_path / "diffs.csv"
    p.write_text(DIFFS_CSV)
    return p


class TestLoadOrderBookDiffs:
    def test_csv_groups_by_timestamp_and_keeps_zero_qty(self, diffs_csv):
        diffs = load_order_book_diffs_csv(diffs_csv)
        assert [d["timestamp"] for d in diffs] == [1000.0, 1001.0]
        assert diffs[0]["bid_diffs"] == [(Decimal("50000"), Decimal("1.5"))]
        assert diffs[0]["ask_diffs"] == [(Decimal("50100"), Decimal("0"))]
        assert diffs[1]["bid_diffs"] == [(Decimal("49900"), Decimal("2"))]
        assert diffs[1]["ask_diffs"] == []

    def test_parquet(self, tmp_path):
        pd = pytest.importorskip("pandas")
        pytest.importorskip("pyarrow")
        path = tmp_path / "diffs.parquet"
        pd.DataFrame(
            {
                "timestamp": [1000.0, 1000.0],
                "trading_pair": ["BTC-USDT", "BTC-USDT"],
                "side": ["bid", "ask"],
                "price": ["50000", "50100"],
                "quantity": ["1.5", "0"],
            }
        ).to_parquet(path)
        diffs = load_order_book_diffs_parquet(path)
        assert len(diffs) == 1
        assert diffs[0]["bid_diffs"] == [(Decimal("50000"), Decimal("1.5"))]
        assert diffs[0]["ask_diffs"] == [(Decimal("50100"), Decimal("0"))]
        assert auto_load(path, "order_book_diffs")[0]["timestamp"] == 1000.0


# ---------------------------------------------------------------------------
# ReplayDataSource tests
# ---------------------------------------------------------------------------


class TestReplayDataSource:
    def test_add_trades(self, trades_csv):
        trades = load_trades_csv(trades_csv)
        source = ReplayDataSource()
        source.add_trades(trades)
        assert source.event_count == 3

    def test_events_ordered(self, trades_csv, candles_csv):
        trades = load_trades_csv(trades_csv)
        candles = load_candles_csv(candles_csv)
        source = ReplayDataSource()
        source.add_trades(trades)
        source.add_candles(candles, generate_order_book=False)

        events = list(source.events())
        timestamps = [e.timestamp for e in events]
        assert timestamps == sorted(timestamps)

    def test_time_range(self, trades_csv):
        trades = load_trades_csv(trades_csv)
        source = ReplayDataSource()
        source.add_trades(trades)
        assert source.time_range == (1000.0, 1002.0)

    def test_time_filter(self, trades_csv):
        trades = load_trades_csv(trades_csv)
        source = ReplayDataSource()
        source.add_trades(trades)

        events = list(source.events(start_time=1001.0, end_time=1001.5))
        assert len(events) == 1
        assert events[0].timestamp == 1001.0

    def test_empty_source(self):
        source = ReplayDataSource()
        assert source.event_count == 0
        assert source.time_range is None
        assert list(source.events()) == []

    def test_candle_generates_order_book(self, candles_csv):
        candles = load_candles_csv(candles_csv)
        source = ReplayDataSource()
        source.add_candles(candles, generate_order_book=True)

        # 2 candles + 2 synthetic order book snapshots = 4 events
        assert source.event_count == 4

        ob_events = [
            e for e in source.events() if e.event_type == ReplayEventType.ORDER_BOOK_SNAPSHOT
        ]
        assert len(ob_events) == 2

        # Check synthetic book has bids and asks
        snapshot = ob_events[0]
        assert len(snapshot.data["bids"]) > 0
        assert len(snapshot.data["asks"]) > 0

    def test_add_order_book_snapshots(self, order_book_csv):
        snapshots = load_order_book_snapshots_csv(order_book_csv)
        source = ReplayDataSource()
        source.add_order_book_snapshots(snapshots)
        assert source.event_count == 2

    def test_add_order_book_diffs_applies_to_book(self, diffs_csv):
        source = ReplayDataSource()
        source.add_order_book_snapshots(
            [
                {
                    "timestamp": 999.0,
                    "trading_pair": "BTC-USDT",
                    "bids": [(Decimal("50000"), Decimal("1"))],
                    "asks": [(Decimal("50100"), Decimal("1"))],
                }
            ]
        )
        source.add_order_book_diffs(load_order_book_diffs_csv(diffs_csv, "BTC-USDT"))
        book = SimulatedOrderBook("BTC-USDT")
        events = list(source.events())
        assert [e.event_type for e in events] == [
            ReplayEventType.ORDER_BOOK_SNAPSHOT,
            ReplayEventType.ORDER_BOOK_DIFF,
            ReplayEventType.ORDER_BOOK_DIFF,
        ]
        for e in events:
            apply_replay_event(e, {"BTC-USDT": book})
        assert book.get_depth(TradeType.BUY, 10) == [
            (Decimal("50000"), Decimal("1.5")),
            (Decimal("49900"), Decimal("2")),
        ]
        assert book.get_depth(TradeType.SELL, 10) == []

    def test_same_timestamp_ties_ordered_by_type_then_insertion(self):
        source = ReplayDataSource()
        source.add_trades(
            [
                {"timestamp": 5.0, "trading_pair": "P", "price": 1, "amount": 1, "tag": "t1"},
                {"timestamp": 5.0, "trading_pair": "P", "price": 1, "amount": 1, "tag": "t2"},
            ]
        )
        source.add_order_book_diffs(
            [{"timestamp": 5.0, "trading_pair": "P", "bid_diffs": [], "ask_diffs": []}]
        )
        source.add_order_book_snapshots(
            [{"timestamp": 5.0, "trading_pair": "P", "bids": [], "asks": []}]
        )
        events = list(source.events())
        assert [e.event_type for e in events] == [
            ReplayEventType.ORDER_BOOK_SNAPSHOT,
            ReplayEventType.ORDER_BOOK_DIFF,
            ReplayEventType.TRADE,
            ReplayEventType.TRADE,
        ]
        assert [e.data.get("tag") for e in events[2:]] == ["t1", "t2"]

    def test_tape_events_keep_insertion_order_and_precede_float_events_at_same_ns(self):
        source = ReplayDataSource()
        source.add_order_book_snapshots(
            [{"timestamp": 1.0, "trading_pair": "P", "bids": [], "asks": []}]
        )
        tape_events = [
            ReplayEvent(1.0, ReplayEventType.TRADE, "P", {"n": 0}, ts_ns=1_000_000_000, seq=0),
            ReplayEvent(1.0, ReplayEventType.ORDER_BOOK_DIFF, "P", {"n": 1}, ts_ns=1_000_000_000),
        ]
        source._events.extend(tape_events)  # noqa: SLF001
        source._sorted = False  # noqa: SLF001
        events = list(source.events())
        assert [e.data.get("n") for e in events[:2]] == [0, 1]
        assert events[2].event_type == ReplayEventType.ORDER_BOOK_SNAPSHOT


# ---------------------------------------------------------------------------
# apply_replay_event tests
# ---------------------------------------------------------------------------


class TestApplyReplayEvent:
    def test_apply_snapshot(self):
        book = SimulatedOrderBook("BTC-USDT")
        books = {"BTC-USDT": book}

        source = ReplayDataSource()
        source.add_order_book_snapshots(
            [
                {
                    "timestamp": 1000.0,
                    "trading_pair": "BTC-USDT",
                    "bids": [(Decimal("50000"), Decimal("1.0"))],
                    "asks": [(Decimal("50100"), Decimal("1.0"))],
                }
            ]
        )

        for event in source.events():
            apply_replay_event(event, books)

        assert book.best_bid == Decimal("50000")
        assert book.best_ask == Decimal("50100")

    def test_legacy_trade_without_flag_mutates_book(self):
        book = SimulatedOrderBook("BTC-USDT")
        book.apply_snapshot(bids=[(Decimal("50000"), Decimal("5"))], asks=[])
        trade = ReplayEvent(
            1.0,
            ReplayEventType.TRADE,
            "BTC-USDT",
            {"price": "50000", "amount": "2", "is_buyer_maker": True},
        )
        apply_replay_event(trade, {"BTC-USDT": book})
        assert book.get_depth(TradeType.BUY, 1) == [(Decimal("50000"), Decimal("3"))]

    def test_apply_trade(self):
        book = SimulatedOrderBook("BTC-USDT")
        book.apply_snapshot(
            bids=[(Decimal("50000"), Decimal("5.0"))],
            asks=[(Decimal("50100"), Decimal("5.0"))],
        )
        books = {"BTC-USDT": book}

        source = ReplayDataSource()
        source.add_trades(
            [
                {
                    "timestamp": 1000.0,
                    "trading_pair": "BTC-USDT",
                    "trade_id": "t1",
                    "price": Decimal("50100"),
                    "amount": Decimal("2.0"),
                    "is_buyer_maker": False,  # buy aggressor consumes asks
                }
            ]
        )

        for event in source.events():
            apply_replay_event(event, books)

        assert book.last_trade_price == Decimal("50100")
        # 5.0 - 2.0 = 3.0 remaining at 50100
        depth = book.get_depth(TradeType.SELL, levels=1)
        assert depth[0] == (Decimal("50100"), Decimal("3.0"))

    def test_unknown_pair_ignored(self):
        books = {"ETH-USDT": SimulatedOrderBook("ETH-USDT")}
        source = ReplayDataSource()
        source.add_trades(
            [
                {
                    "timestamp": 1000.0,
                    "trading_pair": "BTC-USDT",
                    "trade_id": "t1",
                    "price": Decimal("50100"),
                    "amount": Decimal("1.0"),
                    "is_buyer_maker": False,
                }
            ]
        )

        # Should not raise
        for event in source.events():
            apply_replay_event(event, books)

    def test_full_replay_flow(self, candles_csv):
        """End-to-end: load candles -> generate synthetic book -> apply to order book."""
        candles = load_candles_csv(candles_csv)
        source = ReplayDataSource()
        source.add_candles(candles, generate_order_book=True, spread_bps=Decimal("10"))

        book = SimulatedOrderBook("BTC-USDT")
        books = {"BTC-USDT": book}

        for event in source.events():
            apply_replay_event(event, books)

        # After replaying both candles, book should have prices around 50200 (last close)
        assert book.best_bid is not None
        assert book.best_ask is not None
        assert book.best_bid < book.best_ask
