"""Regression tests for round 3 of the tape-replay review (#86)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from data_type_primitives.common import TradeType as DtpTradeType
from data_type_primitives.order_book import OrderBookEntry
from data_type_primitives.tape import (
    BookDeltaRecord,
    BookSnapshotRecord,
    QuoteRecord,
    TapeHeader,
    TapeWriter,
    TradeRecord,
)

from market_simulator.core.types import TradeType
from market_simulator.hb_compat.sandbox_engine import SandboxConfig, SandboxEngine
from market_simulator.replay.data_types import ReplayEventType
from market_simulator.replay.replay_source import ReplayDataSource, apply_replay_event
from market_simulator.simulator.exchange import SimulatedExchangeConfig
from market_simulator.simulator.order_book import SimulatedOrderBook

D = Decimal
PAIR = "BTC-USDT"
BASE_NS = 1_700_000_000_000_000_000
MS = 1_000_000


def _lv(levels):
    return tuple(OrderBookEntry(price=D(p), quantity=D(q)) for p, q in levels)


def _snap(ns, seq, bids, asks, pair=PAIR):
    return BookSnapshotRecord(
        venue="v", trading_pair=pair, recv_ts_ns=ns, seq=seq, bids=_lv(bids), asks=_lv(asks)
    )


def _delta(ns, seq, bids=(), asks=(), pair=PAIR):
    return BookDeltaRecord(
        venue="v", trading_pair=pair, recv_ts_ns=ns, seq=seq, bids=_lv(bids), asks=_lv(asks)
    )


def _trade(ns, seq, tid="t", pair=PAIR, price=100):
    return TradeRecord(
        venue="v",
        trading_pair=pair,
        recv_ts_ns=ns,
        seq=seq,
        price=D(price),
        size=D(1),
        side=DtpTradeType.SELL,
        trade_id=tid,
    )


def _quote(ns, seq, bid=(100, 5), ask=(101, 4)):
    return QuoteRecord(
        venue="v",
        trading_pair=PAIR,
        recv_ts_ns=ns,
        seq=seq,
        bid_price=D(bid[0]),
        bid_size=D(bid[1]),
        ask_price=D(ask[0]),
        ask_size=D(ask[1]),
    )


_created = iter(range(1, 10_000))


def _write(path: Path, records, session_id: str | None = None) -> Path:
    extra = {"session_id": session_id} if session_id is not None else {}
    header = TapeHeader(created_ts_ns=BASE_NS + next(_created), extra=extra)
    with TapeWriter(path, header) as writer:
        for record in records:
            writer.write(record)
    return path


def _book_of(source: ReplayDataSource) -> SimulatedOrderBook:
    book = SimulatedOrderBook(PAIR)
    for event in source.events():
        apply_replay_event(event, {PAIR: book})
    return book


class TestPerFileGapDetection:
    def test_restarted_seq_with_fresh_snapshot_is_not_a_gap(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [
                _snap(BASE_NS + MS, 1, [(100, 5)], [(101, 4)]),
                _delta(BASE_NS + 2 * MS, 1, bids=[(100, 6)]),
                _delta(BASE_NS + 3 * MS, 2, bids=[(100, 7)]),
            ],
        )
        b = _write(
            tmp_path / "b.tape",
            [
                _snap(BASE_NS + 10 * MS, 1, [(90, 1)], [(91, 2)]),
                _delta(BASE_NS + 11 * MS, 1, bids=[(90, 3)]),
            ],
        )
        source = ReplayDataSource()
        source.add_tape(a)
        stats = source.add_tape(b)

        assert stats.gaps_total == 0
        assert stats.session_breaks >= 1
        assert stats.deltas_dropped == 0
        book = _book_of(source)
        assert book.get_depth(TradeType.BUY, 10) == [(D(90), D(3))]
        assert book.get_depth(TradeType.SELL, 10) == [(D(91), D(2))]

    def test_in_file_gap_is_still_detected_and_resets_the_book(self, tmp_path):
        path = _write(
            tmp_path / "a.tape",
            [
                _snap(BASE_NS + MS, 0, [(100, 5)], [(101, 4)]),
                _delta(BASE_NS + 2 * MS, 0, bids=[(100, 6)]),
                _delta(BASE_NS + 3 * MS, 2, bids=[(100, 9)]),
            ],
        )
        source = ReplayDataSource()
        stats = source.add_tape(path)

        assert stats.gaps_total == 1
        assert stats.book_resets == 1
        assert _book_of(source).get_depth(TradeType.BUY, 10) == []

    def test_overlapping_files_interleave_by_time(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_trade(BASE_NS + n * MS, i, f"a{n}", pair="P1") for i, n in enumerate((1, 3, 5))],
        )
        b = _write(
            tmp_path / "b.tape",
            [_trade(BASE_NS + n * MS, i, f"b{n}", pair="P2") for i, n in enumerate((2, 4))],
        )
        source = ReplayDataSource()
        source.add_tape(a, b)

        assert [e.data["trade_id"] for e in source.events()] == ["a1", "b2", "a3", "b4", "a5"]

    def test_adding_a_tape_does_not_reopen_earlier_files(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_snap(BASE_NS + MS, 0, [(100, 5)], [(101, 4)])])
        b = _write(tmp_path / "b.tape", [_delta(BASE_NS + 2 * MS, 0, bids=[(100, 7)])])
        source = ReplayDataSource()
        source.add_tape(a)
        a.unlink()
        stats = source.add_tape(b)

        assert stats.snapshots == 1 and stats.deltas == 1
        assert _book_of(source).get_depth(TradeType.BUY, 10) == [(D(100), D(7))]


class TestCrossFileContinuity:
    def _stream(self, tmp_path, first_seqs, second_seqs):
        a = _write(
            tmp_path / "a.tape",
            [_trade(BASE_NS + (i + 1) * MS, s, f"a{s}") for i, s in enumerate(first_seqs)],
        )
        b = _write(
            tmp_path / "b.tape",
            [_trade(BASE_NS + (i + 10) * MS, s, f"b{s}") for i, s in enumerate(second_seqs)],
        )
        source = ReplayDataSource()
        source.add_tape(a)
        return source.add_tape(b)

    def test_continuous_rotation_has_no_gap(self, tmp_path):
        stats = self._stream(tmp_path, [1, 2], [3, 4])
        assert stats.gaps_total == 0 and stats.session_breaks == 0

    def test_jump_is_a_cross_file_gap(self, tmp_path):
        stats = self._stream(tmp_path, [1, 2], [5, 6])
        assert stats.gaps_total == 1
        assert stats.gaps_by_gap_kind["seq_cross_file"] == 1
        assert stats.session_breaks == 0

    def test_restart_at_one_is_a_session_break(self, tmp_path):
        stats = self._stream(tmp_path, [1, 2, 3], [1, 2])
        assert stats.session_breaks == 1
        assert stats.gaps_total == 0

    def test_book_delta_cross_file_gap_resets_book(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_snap(BASE_NS + MS, 0, [(100, 5)], [(101, 4)]), _delta(BASE_NS + 2 * MS, 0)],
        )
        b = _write(tmp_path / "b.tape", [_delta(BASE_NS + 3 * MS, 5, bids=[(100, 9)])])
        source = ReplayDataSource()
        source.add_tape(a)
        stats = source.add_tape(b)

        assert stats.gaps_by_gap_kind["seq_cross_file"] == 1
        assert stats.book_resets == 1


class TestQuotes:
    def test_quotes_and_trades_replay_an_l1_book(self, tmp_path):
        path = _write(
            tmp_path / "q.tape",
            [
                _quote(BASE_NS + MS, 0),
                _quote(BASE_NS + 2 * MS, 1, bid=(100, 0), ask=(102, 3)),  # empty bid side
                _trade(BASE_NS + 3 * MS, 0),
            ],
        )
        source = ReplayDataSource()
        stats = source.add_tape(path)
        events = list(source.events())

        assert stats.quotes == 2 and stats.gaps_total == 0
        assert [e.data.get("source") for e in events[:2]] == ["quote", "quote"]
        assert events[0].data["bids"] == [(D(100), D(5))]
        book = _book_of(source)
        assert book.get_depth(TradeType.BUY, 10) == []
        assert book.get_depth(TradeType.SELL, 10) == [(D(102), D(3))]

    def test_quote_stream_gap_does_not_reset(self, tmp_path):
        path = _write(tmp_path / "q.tape", [_quote(BASE_NS + MS, 0), _quote(BASE_NS + 2 * MS, 5)])
        source = ReplayDataSource()
        stats = source.add_tape(path)
        assert stats.gaps_total == 1 and stats.book_resets == 0
        assert _book_of(source).get_depth(TradeType.BUY, 10) == [(D(100), D(5))]


class TestTapeBookTradesAuthoritative:
    def test_tape_trade_does_not_consume_depth(self, tmp_path):
        path = _write(
            tmp_path / "t.tape",
            [_snap(BASE_NS + MS, 0, [(100, 5)], [(101, 4)]), _trade(BASE_NS + 2 * MS, 0)],
        )
        source = ReplayDataSource()
        source.add_tape(path)
        (trade,) = [e for e in source.events() if e.event_type == ReplayEventType.TRADE]
        assert trade.data["book_authoritative"] is True

        book = SimulatedOrderBook(PAIR)
        book.apply_snapshot(bids=[(D(100), D(5))], asks=[(D(101), D(4))])
        apply_replay_event(trade, {PAIR: book})
        assert book.get_depth(TradeType.BUY, 10) == [(D(100), D(5))]
        assert book.last_trade_price == D(100)

    def test_csv_trades_on_other_pairs_still_allowed(self, tmp_path):
        path = _write(tmp_path / "t.tape", [_snap(BASE_NS + MS, 0, [(100, 5)], [(101, 4)])])
        source = ReplayDataSource()
        source.add_trades([{"timestamp": 1.0, "trading_pair": "ETH-USDT", "price": 5, "amount": 1}])
        source.add_tape(path)
        assert source.event_count == 2

    def test_csv_trade_then_tape_for_same_pair_raises(self, tmp_path):
        path = _write(tmp_path / "t.tape", [_trade(BASE_NS + MS, 0)])
        source = ReplayDataSource()
        source.add_trades([{"timestamp": 1.0, "trading_pair": PAIR, "price": 100, "amount": 2}])
        with pytest.raises(ValueError, match="Mixing tape"):
            source.add_tape(path)
        assert source.event_count == 1

    def test_tape_then_csv_trade_for_same_pair_raises(self, tmp_path):
        path = _write(tmp_path / "t.tape", [_trade(BASE_NS + MS, 0)])
        source = ReplayDataSource()
        source.add_tape(path)
        with pytest.raises(ValueError, match="Mixing tape"):
            source.add_trades([{"timestamp": 1.0, "trading_pair": PAIR, "price": 1, "amount": 1}])


class TestSessionBreakClearsQuoteBook:
    def test_restart_trade_before_first_quote_sees_empty_book(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_quote(BASE_NS + MS, 1), _trade(BASE_NS + 2 * MS, 1), _trade(BASE_NS + 3 * MS, 2)],
        )
        b = _write(
            tmp_path / "b.tape",
            [_trade(BASE_NS + 10 * MS, 1, "b1"), _quote(BASE_NS + 11 * MS, 1, (90, 1), (91, 2))],
        )
        source = ReplayDataSource()
        source.add_tape(a)
        stats = source.add_tape(b)
        assert stats.session_breaks >= 1

        book = SimulatedOrderBook(PAIR)
        for event in source.events():
            apply_replay_event(event, {PAIR: book})
            if event.data.get("trade_id") == "b1":
                assert book.get_depth(TradeType.BUY, 10) == []
                assert book.get_depth(TradeType.SELL, 10) == []
        assert book.get_depth(TradeType.BUY, 10) == [(D(90), D(1))]

    def test_restart_with_fresh_quote_first_keeps_quote(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_quote(BASE_NS + MS, 1), _trade(BASE_NS + 2 * MS, 1)])
        b = _write(
            tmp_path / "b.tape",
            [_quote(BASE_NS + 10 * MS, 1, (90, 1), (91, 2)), _trade(BASE_NS + 11 * MS, 1, "b1")],
        )
        source = ReplayDataSource()
        source.add_tape(a)
        source.add_tape(b)
        assert _book_of(source).get_depth(TradeType.BUY, 10) == [(D(90), D(1))]


def _two_exchange_engine() -> SandboxEngine:
    config = SandboxConfig(
        exchanges=[
            SimulatedExchangeConfig(
                name="sim_a", trading_pairs=["BTC-USDT"], initial_balances={"USDT": D(1)}
            ),
            SimulatedExchangeConfig(
                name="sim_b", trading_pairs=["ETH-USDT"], initial_balances={"USDT": D(1)}
            ),
        ],
    )
    return SandboxEngine(config)


def _snap_source(pair: str, ts: float) -> ReplayDataSource:
    source = ReplayDataSource()
    source.add_order_book_snapshots(
        [{"timestamp": ts, "trading_pair": pair, "bids": [(D(1), D(1))], "asks": [(D(2), D(1))]}]
    )
    return source


class TestRunEventsMerge:
    def test_distinct_float_ts_in_one_ns_keep_chronological_order_across_sources(self):
        engine = _two_exchange_engine()
        # Registered in reverse chronological order: the LATER float ts is source 0.
        engine.add_replay_data("sim_a", _snap_source("BTC-USDT", 1000.0000000004))
        engine.add_replay_data("sim_b", _snap_source("ETH-USDT", 1000.0000000002))
        seen: list[str] = []

        engine.run_events(lambda e, c: seen.append(e.trading_pair))

        assert seen == ["ETH-USDT", "BTC-USDT"]

    def test_pre_window_records_are_streamed_not_buffered(self):
        pulled = []

        class Counting(ReplayDataSource):
            def events(self, start_time=None, end_time=None):
                for event in super().events(start_time, end_time):
                    pulled.append(event)
                    yield event

        source = Counting()
        source.add_order_book_snapshots(
            [
                {
                    "timestamp": 1000.0 + i,
                    "trading_pair": "BTC-USDT",
                    "bids": [(D(1), D(1))],
                    "asks": [(D(2), D(1))],
                }
                for i in range(60)
            ]
        )
        config = SandboxConfig(
            start_timestamp=1010.0,
            end_timestamp=1059.0,
            exchanges=[
                SimulatedExchangeConfig(
                    name="sim_a", trading_pairs=["BTC-USDT"], initial_balances={"USDT": D(1)}
                )
            ],
        )
        engine = SandboxEngine(config)
        engine.add_replay_data("sim_a", source)
        at_first_callback: list[int] = []

        result = engine.run_events(lambda e, c: at_first_callback.append(len(pulled)))

        assert result.ticks_processed == 50
        assert at_first_callback[0] <= 12  # 10 warm-up + first in-window + small look-ahead
