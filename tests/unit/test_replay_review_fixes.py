"""Regression tests for the Codex review of the tape-replay PR (#86)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from data_type_primitives.common import TradeType as DtpTradeType
from data_type_primitives.order_book import OrderBookEntry
from data_type_primitives.tape import (
    BookDeltaRecord,
    BookSnapshotRecord,
    TapeWriter,
    TradeRecord,
    ns_to_seconds,
)

from market_simulator.core.clock import SimulatedClock
from market_simulator.core.types import TradeType
from market_simulator.replay.data_loader import load_order_book_diffs_csv
from market_simulator.replay.data_types import ReplayEventType
from market_simulator.replay.replay_source import ReplayDataSource, apply_replay_event
from market_simulator.simulator.order_book import SimulatedOrderBook

D = Decimal
PAIR = "BTC-USDT"
BASE_NS = 1_700_000_000_000_000_000
MS = 1_000_000


def _lv(levels):
    return tuple(OrderBookEntry(price=D(p), quantity=D(q)) for p, q in levels)


def _snap(ns, seq, bids, asks):
    return BookSnapshotRecord(
        venue="v", trading_pair=PAIR, recv_ts_ns=ns, seq=seq, bids=_lv(bids), asks=_lv(asks)
    )


def _delta(ns, seq, bids=(), asks=()):
    return BookDeltaRecord(
        venue="v", trading_pair=PAIR, recv_ts_ns=ns, seq=seq, bids=_lv(bids), asks=_lv(asks)
    )


def _trade(ns, seq, tid="t"):
    return TradeRecord(
        venue="v",
        trading_pair=PAIR,
        recv_ts_ns=ns,
        seq=seq,
        price=D(100),
        size=D(1),
        side=DtpTradeType.SELL,
        trade_id=tid,
    )


def _write(path: Path, records) -> Path:
    with TapeWriter(path) as writer:
        for record in records:
            writer.write(record)
    return path


class TestGapBookReset:
    def test_book_gap_clears_stale_book_and_is_counted(self, tmp_path):
        path = _write(
            tmp_path / "t.tape",
            [
                _snap(BASE_NS + MS, 0, [(100, 5)], [(101, 4)]),
                _delta(BASE_NS + 2 * MS, 0, bids=[(100, 6)]),
                _delta(BASE_NS + 3 * MS, 2, bids=[(100, 9)]),  # seq gap
            ],
        )
        source = ReplayDataSource()
        stats = source.add_tape(path)
        book = SimulatedOrderBook(PAIR)
        events = list(source.events())
        for event in events:
            apply_replay_event(event, {PAIR: book})

        resets = [e for e in events if e.data.get("reset_reason") == "gap"]
        assert len(resets) == 1
        assert resets[0].event_type == ReplayEventType.ORDER_BOOK_SNAPSHOT
        assert resets[0].data["bids"] == [] and resets[0].data["asks"] == []
        assert stats.book_resets == 1
        assert book.get_depth(TradeType.BUY, 10) == []
        assert book.get_depth(TradeType.SELL, 10) == []


class TestEffectiveMergeTime:
    def test_late_record_is_replayed_at_high_water_mark(self, tmp_path):
        path = _write(
            tmp_path / "t.tape",
            [
                _trade(BASE_NS + 5 * MS, 0, "a"),
                _trade(BASE_NS + 2 * MS, 1, "late"),  # out of order
                _trade(BASE_NS + 6 * MS, 2, "c"),
            ],
        )
        source = ReplayDataSource()
        source.add_tape(path)
        events = list(source.events())

        assert [e.data["trade_id"] for e in events] == ["a", "late", "c"]
        late = events[1]
        assert late.ts_ns == BASE_NS + 5 * MS
        assert late.timestamp == ns_to_seconds(BASE_NS + 5 * MS)
        assert late.data["recv_ts_ns"] == BASE_NS + 2 * MS


class TestContinuationFile:
    def test_book_validity_persists_across_add_tape_calls(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_snap(BASE_NS + MS, 0, [(100, 5)], [(101, 4)])])
        b = _write(tmp_path / "b.tape", [_delta(BASE_NS + 2 * MS, 1, bids=[(100, 7)])])
        source = ReplayDataSource()
        source.add_tape(a)
        stats = source.add_tape(b)

        assert stats.deltas == 1
        assert stats.deltas_dropped == 0
        book = SimulatedOrderBook(PAIR)
        for event in source.events():
            apply_replay_event(event, {PAIR: book})
        assert book.get_depth(TradeType.BUY, 10) == [(D(100), D(7))]


class TestFloatTimestampOrdering:
    def test_raw_float_order_wins_within_one_rounded_ns(self):
        source = ReplayDataSource()
        source.add_order_book_snapshots(
            [{"timestamp": 1.0000000004, "trading_pair": "P", "bids": [], "asks": []}]
        )
        source.add_trades(
            [{"timestamp": 1.0000000002, "trading_pair": "P", "price": 1, "amount": 1}]
        )
        events = list(source.events())
        assert [e.event_type for e in events] == [
            ReplayEventType.TRADE,
            ReplayEventType.ORDER_BOOK_SNAPSHOT,
        ]


class TestDiffLoaderGrouping:
    def test_csv_groups_by_timestamp_and_pair(self, tmp_path):
        p = tmp_path / "d.csv"
        p.write_text(
            "timestamp,trading_pair,side,price,quantity\n"
            "1000.0,BTC-USDT,bid,50000,1\n"
            "1000.0,ETH-USDT,bid,3000,2\n"
        )
        diffs = load_order_book_diffs_csv(p)
        assert {d["trading_pair"]: d["bid_diffs"] for d in diffs} == {
            "BTC-USDT": [(D(50000), D(1))],
            "ETH-USDT": [(D(3000), D(2))],
        }


class TestClockSetTimeRoundTrip:
    def test_set_time_of_current_time_keeps_exact_ns(self):
        clock = SimulatedClock()
        clock.set_time_ns(BASE_NS + 1)
        clock.set_time(clock.current_time)  # float round-trip would land below BASE_NS + 1
        assert clock.time_ns() == BASE_NS + 1

        clock.set_time_ns(BASE_NS + 999_999_999)
        clock.set_time(clock.current_time)  # ... or above
        assert clock.time_ns() == BASE_NS + 999_999_999
