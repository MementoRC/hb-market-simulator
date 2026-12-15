"""Regression tests for codex round 5 of the tape-replay review (#92): session epochs."""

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
from market_simulator.replay.replay_source import ReplayDataSource, apply_replay_event
from market_simulator.simulator.order_book import SimulatedOrderBook

D = Decimal
PAIR = "BTC-USDT"
BASE_NS = 1_700_000_000_000_000_000
MS = 1_000_000

_created = iter(range(1, 10_000))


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


def _write(path: Path, records, session_id: str | None = None) -> Path:
    extra = {"session_id": session_id} if session_id is not None else {}
    header = TapeHeader(created_ts_ns=BASE_NS + next(_created), extra=extra)
    with TapeWriter(path, header) as writer:
        for record in records:
            writer.write(record)
    return path


def _final_book(source: ReplayDataSource) -> SimulatedOrderBook:
    book = SimulatedOrderBook(PAIR)
    for event in source.events():
        apply_replay_event(event, {PAIR: book})
    return book


class TestOverlappingOldSessionCannotTouchBook:
    def test_old_session_quote_after_restart_cannot_survive(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [
                _quote(BASE_NS + MS, 1),
                _trade(BASE_NS + 2 * MS, 1, "a1"),
                _quote(BASE_NS + 12 * MS, 2),  # old session, recorded after the restart
            ],
        )
        b = _write(
            tmp_path / "b.tape",
            [
                _quote(BASE_NS + 10 * MS, 1, (90, 1), (91, 2)),
                _trade(BASE_NS + 15 * MS, 1, "b1"),
            ],
        )
        source = ReplayDataSource()
        source.add_tape(a)
        stats = source.add_tape(b)

        book = _final_book(source)
        assert book.get_depth(TradeType.SELL, 10) == [(D(91), D(2))]
        assert book.get_depth(TradeType.BUY, 10) == [(D(90), D(1))]
        assert stats.stale_records_dropped == 1


class TestTradeFirstRestart:
    def test_trade_first_restart_after_quote_only_session_resets_first(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_quote(BASE_NS + MS, 1), _quote(BASE_NS + 2 * MS, 2)])
        b = _write(
            tmp_path / "b.tape",
            [_trade(BASE_NS + 10 * MS, 1, "b1"), _quote(BASE_NS + 11 * MS, 1, (90, 1), (91, 2))],
        )
        source = ReplayDataSource()
        source.add_tape(a)
        stats = source.add_tape(b)
        assert stats.session_breaks == 1

        book = SimulatedOrderBook(PAIR)
        seen_trade = False
        for event in source.events():
            apply_replay_event(event, {PAIR: book})
            if event.data.get("trade_id") == "b1":
                seen_trade = True
                assert book.get_depth(TradeType.BUY, 10) == []
                assert book.get_depth(TradeType.SELL, 10) == []
        assert seen_trade
        assert book.get_depth(TradeType.SELL, 10) == [(D(91), D(2))]


class TestSeqZeroIsAGap:
    def test_seq_zero_after_history_is_a_gap_not_a_break(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_quote(BASE_NS + MS, 1), _trade(BASE_NS + 2 * MS, 1), _trade(BASE_NS + 3 * MS, 2)],
        )
        b = _write(tmp_path / "b.tape", [_trade(BASE_NS + 10 * MS, 0, "b0")])
        source = ReplayDataSource()
        source.add_tape(a)
        stats = source.add_tape(b)

        assert stats.session_breaks == 0
        assert stats.gaps_by_gap_kind["seq_cross_file"] == 1
        assert stats.book_resets == 0
        assert _final_book(source).get_depth(TradeType.BUY, 10) == [(D(100), D(5))]


class TestFullDepthGapAfterSameFileSnapshot:
    def test_delta_gap_after_earlier_snapshot_in_same_file_invalidates(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_snap(BASE_NS + MS, 1, [(100, 5)], [(101, 4)]), _delta(BASE_NS + 2 * MS, 1)],
        )
        b = _write(
            tmp_path / "b.tape",
            [
                _snap(BASE_NS + 10 * MS, 2, [(100, 6)], [(101, 4)]),
                _delta(BASE_NS + 11 * MS, 5, bids=[(100, 9)]),  # missing deltas 2..4
            ],
        )
        source = ReplayDataSource()
        source.add_tape(a)
        stats = source.add_tape(b)

        assert stats.gaps_by_gap_kind["seq_cross_file"] == 1
        assert stats.book_resets == 1
        assert _final_book(source).get_depth(TradeType.BUY, 10) == []


class TestDeltaOnlyPairMixing:
    def _delta_only(self, tmp_path):
        return _write(
            tmp_path / "d.tape",
            [
                _delta(BASE_NS + MS, 1, bids=[(100, 1)]),
                _delta(BASE_NS + 2 * MS, 2, bids=[(100, 2)]),
            ],
        )

    def test_tape_then_csv_trade_raises(self, tmp_path):
        source = ReplayDataSource()
        source.add_tape(self._delta_only(tmp_path))
        with pytest.raises(ValueError, match="Mixing tape"):
            source.add_trades([{"timestamp": 1.0, "trading_pair": PAIR, "price": 1, "amount": 1}])

    def test_csv_trade_then_tape_raises_atomically(self, tmp_path):
        source = ReplayDataSource()
        source.add_trades([{"timestamp": 1.0, "trading_pair": PAIR, "price": 1, "amount": 1}])
        with pytest.raises(ValueError, match="Mixing tape"):
            source.add_tape(self._delta_only(tmp_path))
        assert source.event_count == 1
