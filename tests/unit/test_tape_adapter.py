"""Tests for the hb-tape adapter (tape -> ReplayEvent) and ReplayDataSource.add_tape."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from data_type_primitives.common import TradeType as DtpTradeType
from data_type_primitives.order_book import OrderBookEntry
from data_type_primitives.tape import (
    BookDeltaRecord,
    BookSnapshotRecord,
    QuoteRecord,
    TapeWriter,
    TradeRecord,
    ns_to_seconds,
)

from market_simulator.core.types import TradeType
from market_simulator.replay.data_types import ReplayEventType
from market_simulator.replay.replay_source import ReplayDataSource, apply_replay_event
from market_simulator.replay.tape_adapter import iter_tape_events
from market_simulator.simulator.order_book import SimulatedOrderBook

D = Decimal
PAIR = "BTC-USDT"
VENUE = "kraken"
BASE_NS = 1_700_000_000_000_000_000
MS = 1_000_000


def _levels(levels):
    return tuple(OrderBookEntry(price=D(p), quantity=D(q)) for p, q in levels)


class TapeBuilder:
    """Deterministic tape builder: one record per millisecond, per-stream seq counters."""

    def __init__(self, venue: str = VENUE, pair: str = PAIR, start_ns: int = BASE_NS) -> None:
        self.venue = venue
        self.pair = pair
        self.ns = start_ns
        self.records: list = []
        self._seq: dict[str, int] = {}

    def _next(self, kind: str, skip: int = 0) -> tuple[int, int]:
        self._seq[kind] = self._seq.get(kind, -1) + 1 + skip
        self.ns += MS
        return self._seq[kind], self.ns

    def _base(self, kind: str, skip: int) -> dict:
        seq, ns = self._next(kind, skip)
        return {"venue": self.venue, "trading_pair": self.pair, "seq": seq, "recv_ts_ns": ns}

    def snapshot(self, bids, asks, skip: int = 0) -> None:
        base = self._base("book_snapshot", skip)
        self.records.append(BookSnapshotRecord(bids=_levels(bids), asks=_levels(asks), **base))

    def delta(self, bids=(), asks=(), skip: int = 0) -> None:
        base = self._base("book_delta", skip)
        self.records.append(BookDeltaRecord(bids=_levels(bids), asks=_levels(asks), **base))

    def trade(self, price, size, side: DtpTradeType, skip: int = 0, trade_id: str = "t") -> None:
        base = self._base("trade", skip)
        self.records.append(
            TradeRecord(price=D(price), size=D(size), side=side, trade_id=trade_id, **base)
        )

    def quote(self, bid=(1, 1), ask=(2, 1)) -> None:
        base = self._base("quote", 0)
        self.records.append(
            QuoteRecord(
                bid_price=D(bid[0]),
                bid_size=D(bid[1]),
                ask_price=D(ask[0]),
                ask_size=D(ask[1]),
                **base,
            )
        )

    def write(self, path: Path) -> Path:
        with TapeWriter(path) as writer:
            for record in self.records:
                writer.write(record)
        return path


def _apply_all(path: Path, book: SimulatedOrderBook):
    source = ReplayDataSource()
    stats = source.add_tape(path)
    for event in source.events():
        apply_replay_event(event, {PAIR: book})
    return stats


class TestRoundTrip:
    def test_reconstructed_book_matches_snapshots_at_checkpoints(self, tmp_path):
        b = TapeBuilder()
        s0 = ([(100, 5), (99, 3)], [(101, 4), (102, 6)])
        s1 = ([(100, 4), (99, 3), (98, 1)], [(102, 5), (103, 2)])
        s2 = ([(100, 3), (98, 1), (97, 7)], [(102, 5), (103, 2), (104, 3)])
        b.snapshot(*s0)
        b.delta(bids=[(100, 4)], asks=[(101, 0), (103, 2)])
        b.delta(bids=[(98, 1)])
        b.delta(asks=[(102, 5)])  # venue publishes the book update BEFORE the trade print
        b.trade(102, 1, DtpTradeType.BUY)
        b.snapshot(*s1)
        b.delta(bids=[(99, 0), (97, 7)], asks=[(104, 3)])
        b.delta(bids=[(100, 3)])
        b.trade(100, 1, DtpTradeType.SELL)
        b.snapshot(*s2)
        path = b.write(tmp_path / "t.tape")

        source = ReplayDataSource()
        stats = source.add_tape(path)
        book = SimulatedOrderBook(PAIR)
        expected = [s1, s2]
        checked = 0
        first_snapshot_seen = False
        for event in source.events():
            if event.event_type == ReplayEventType.ORDER_BOOK_SNAPSHOT:
                if first_snapshot_seen:
                    bids, asks = expected[checked]
                    assert book.get_depth(TradeType.BUY, 100) == [(D(p), D(q)) for p, q in bids]
                    assert book.get_depth(TradeType.SELL, 100) == [(D(p), D(q)) for p, q in asks]
                    checked += 1
                first_snapshot_seen = True
            apply_replay_event(event, {PAIR: book})

        assert checked == 2
        assert stats.snapshots == 3
        assert stats.deltas == 5
        assert stats.trades == 2
        assert stats.gaps_total == 0

    def test_event_shape(self, tmp_path):
        b = TapeBuilder()
        b.snapshot([(100, 5)], [(101, 4)])
        b.delta(bids=[(100, 0)])
        events = list(iter_tape_events(b.write(tmp_path / "t.tape")))
        snap, diff = events
        assert snap.event_type == ReplayEventType.ORDER_BOOK_SNAPSHOT
        assert snap.data["bids"] == [(D(100), D(5))]
        assert snap.ts_ns == BASE_NS + MS
        assert snap.timestamp == ns_to_seconds(snap.ts_ns)
        assert snap.seq == 0
        assert diff.event_type == ReplayEventType.ORDER_BOOK_DIFF
        assert diff.data["bid_diffs"] == [(D(100), D(0))]
        assert diff.data["ask_diffs"] == []
        for key in ("recv_ts_ns", "exch_ts_ns", "venue", "seq", "venue_seq"):
            assert key in diff.data


class TestGapResync:
    def test_seq_gap_drops_deltas_until_next_snapshot(self, tmp_path):
        b = TapeBuilder()
        b.snapshot([(100, 5)], [(101, 4)])
        b.delta(bids=[(100, 6)])  # applied
        b.delta(bids=[(100, 9)], skip=1)  # seq gap -> dropped
        b.delta(asks=[(101, 9)])  # still invalid -> dropped
        b.snapshot([(100, 7)], [(101, 8)])
        b.delta(bids=[(99, 1)])  # applied again
        path = b.write(tmp_path / "t.tape")

        book = SimulatedOrderBook(PAIR)
        stats = _apply_all(path, book)

        assert stats.gaps_total == 1
        assert stats.gaps_by_gap_kind["seq"] == 1
        assert stats.gaps_by_record_kind["book_delta"] == 1
        assert stats.deltas == 2
        assert stats.deltas_dropped == 2
        assert stats.deltas_dropped_before_first_snapshot == 0
        assert book.get_depth(TradeType.BUY, 10) == [(D(100), D(7)), (D(99), D(1))]
        assert book.get_depth(TradeType.SELL, 10) == [(D(101), D(8))]

    def test_deltas_before_first_snapshot_are_dropped_and_counted(self, tmp_path):
        b = TapeBuilder()
        b.delta(bids=[(100, 1)])
        b.delta(bids=[(99, 1)])
        b.snapshot([(100, 5)], [(101, 4)])
        b.delta(bids=[(100, 6)])
        path = b.write(tmp_path / "t.tape")

        book = SimulatedOrderBook(PAIR)
        stats = _apply_all(path, book)

        assert stats.deltas_dropped == 2
        assert stats.deltas_dropped_before_first_snapshot == 2
        assert stats.deltas == 1
        assert book.get_depth(TradeType.BUY, 10) == [(D(100), D(6))]


class TestTrades:
    def test_trade_side_and_timestamp(self, tmp_path):
        b = TapeBuilder()
        b.trade(100, 1, DtpTradeType.SELL, trade_id="a")
        b.trade(101, 2, DtpTradeType.BUY, trade_id="b")
        sell, buy = list(iter_tape_events(b.write(tmp_path / "t.tape")))

        assert sell.event_type == ReplayEventType.TRADE
        assert sell.data["is_buyer_maker"] is True  # SELL aggressor
        assert buy.data["is_buyer_maker"] is False
        assert (sell.data["price"], sell.data["amount"], sell.data["trade_id"]) == (
            D(100),
            D(1),
            "a",
        )
        assert sell.ts_ns == BASE_NS + MS
        assert buy.timestamp == ns_to_seconds(BASE_NS + 2 * MS)

    def test_tape_trade_is_book_authoritative_and_keeps_last_price(self, tmp_path):
        b = TapeBuilder()
        b.snapshot([(100, 5)], [(101, 4)])
        b.trade(100, 2, DtpTradeType.SELL)
        path = b.write(tmp_path / "t.tape")
        calls = []
        book = SimulatedOrderBook(PAIR)
        source = ReplayDataSource()
        source.add_tape(path)
        for event in source.events():
            assert event.data.get("book_authoritative", True) is True
            apply_replay_event(event, {PAIR: book}, on_trade=lambda *a: calls.append(a))
        assert book.get_depth(TradeType.BUY, 10) == [(D(100), D(5))]  # not reduced
        assert book.last_trade_price == D(100)
        assert len(calls) == 1  # on_trade still invoked

    def test_trade_gap_does_not_drop_deltas(self, tmp_path):
        b = TapeBuilder()
        b.snapshot([(100, 5)], [(101, 4)])
        b.trade(100, 1, DtpTradeType.SELL)
        b.trade(100, 1, DtpTradeType.SELL, skip=3)  # trade-stream gap
        b.delta(bids=[(100, 9)])
        path = b.write(tmp_path / "t.tape")

        stats = ReplayDataSource().add_tape(path)

        assert stats.gaps_total == 1
        assert stats.gaps_by_record_kind["trade"] == 1
        assert stats.trades == 2
        assert stats.deltas == 1
        assert stats.deltas_dropped == 0

    def test_quotes_become_l1_snapshots_and_are_counted(self, tmp_path):
        b = TapeBuilder()
        b.quote()
        b.trade(100, 1, DtpTradeType.BUY)
        source = ReplayDataSource()
        stats = source.add_tape(b.write(tmp_path / "t.tape"))
        events = list(source.events())
        assert [e.event_type for e in events] == [
            ReplayEventType.ORDER_BOOK_SNAPSHOT,
            ReplayEventType.TRADE,
        ]
        assert events[0].data["source"] == "quote"
        assert events[0].data["bids"] == [(D(1), D(1))]
        assert events[0].data["asks"] == [(D(2), D(1))]
        assert stats.quotes == 1


def _depth_after(tmp_path, build) -> tuple[list, list]:
    """Replay a tape built by ``build(b)`` and return (bids, asks) best-first."""
    b = TapeBuilder()
    build(b)
    book = SimulatedOrderBook(PAIR)
    _apply_all(b.write(tmp_path / "t.tape"), book)
    return book.get_depth(TradeType.BUY, 10), book.get_depth(TradeType.SELL, 10)


_DEEP = ([(100, 5), (99, 3), (98, 2)], [(101, 4), (102, 6), (103, 1)])


class TestQuotePreservesDepth:
    def test_quote_at_same_best_prices_keeps_deeper_levels(self, tmp_path):
        def build(b):
            b.snapshot(*_DEEP)
            b.quote(bid=(100, 7), ask=(101, 8))

        bids, asks = _depth_after(tmp_path, build)
        assert bids == [(D(100), D(7)), (D(99), D(3)), (D(98), D(2))]
        assert asks == [(D(101), D(8)), (D(102), D(6)), (D(103), D(1))]

    def test_quote_improving_best_bid_adds_level_and_keeps_depth(self, tmp_path):
        def build(b):
            b.snapshot(*_DEEP)
            b.quote(bid=(100.5, 2), ask=(101, 4))

        bids, _ = _depth_after(tmp_path, build)
        assert bids == [(D("100.5"), D(2)), (D(100), D(5)), (D(99), D(3)), (D(98), D(2))]

    def test_quote_moving_best_bid_down_removes_bids_above_only(self, tmp_path):
        def build(b):
            b.snapshot(*_DEEP)
            b.quote(bid=(99, 9), ask=(101, 4))

        bids, _ = _depth_after(tmp_path, build)
        assert bids == [(D(99), D(9)), (D(98), D(2))]

    def test_quote_asks_improve_and_move_up(self, tmp_path):
        def improve(b):
            b.snapshot(*_DEEP)
            b.quote(bid=(100, 5), ask=(100.5, 2))

        def worsen(b):
            b.snapshot(*_DEEP)
            b.quote(bid=(100, 5), ask=(102, 9))

        _, improved = _depth_after(tmp_path, improve)
        assert improved == [(D("100.5"), D(2)), (D(101), D(4)), (D(102), D(6)), (D(103), D(1))]
        (tmp_path / "t.tape").unlink()
        _, worsened = _depth_after(tmp_path, worsen)
        assert worsened == [(D(102), D(9)), (D(103), D(1))]

    def test_later_diff_applies_against_preserved_depth(self, tmp_path):
        def build(b):
            b.snapshot(*_DEEP)
            b.quote(bid=(100, 7), ask=(101, 4))
            b.delta(bids=[(99, 0), (98, 4)], asks=[(102, 1)])

        bids, asks = _depth_after(tmp_path, build)
        assert bids == [(D(100), D(7)), (D(98), D(4))]
        assert asks == [(D(101), D(4)), (D(102), D(1)), (D(103), D(1))]

    def test_quote_only_stream_still_replaces_l1(self, tmp_path):
        def build(b):
            b.quote(bid=(100, 1), ask=(101, 1))
            b.quote(bid=(99, 1), ask=(102, 1))

        bids, asks = _depth_after(tmp_path, build)
        assert bids == [(D(99), D(1))]
        assert asks == [(D(102), D(1))]


class TestMerge:
    def test_two_tapes_ordered_by_recv_ts(self, tmp_path):
        a = TapeBuilder(venue="v1", pair="BTC-USDT", start_ns=BASE_NS)
        c = TapeBuilder(venue="v2", pair="ETH-USDT", start_ns=BASE_NS + MS // 2)
        for _ in range(3):
            a.trade(100, 1, DtpTradeType.BUY)
            c.trade(10, 1, DtpTradeType.SELL)
        pa = a.write(tmp_path / "a.tape")
        pc = c.write(tmp_path / "c.tape")

        events = list(iter_tape_events(pc, pa))

        ns = [e.ts_ns for e in events]
        assert ns == sorted(ns)
        assert len(events) == 6
        assert [e.trading_pair for e in events[:2]] == ["BTC-USDT", "ETH-USDT"]
        assert {e.data["venue"] for e in events} == {"v1", "v2"}
