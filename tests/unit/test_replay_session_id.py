"""Session breaks from the tape header ``session_id``, with seq heuristics for legacy tapes."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from data_type_primitives.order_book import OrderBookEntry
from data_type_primitives.tape import BookDeltaRecord, BookSnapshotRecord, TapeHeader, TapeWriter

from market_simulator.core.types import TradeType
from market_simulator.replay.replay_source import ReplayDataSource, apply_replay_event
from market_simulator.simulator.order_book import SimulatedOrderBook

D = Decimal
PAIR = "BTC-USDT"
BASE_NS = 1_700_000_000_000_000_000
MS = 1_000_000
SID_A = "a" * 32
SID_B = "b" * 32

_created = iter(range(1, 10_000))


def _lv(levels):
    return tuple(OrderBookEntry(price=D(p), quantity=D(q)) for p, q in levels)


def _snap(ms, seq, bids=((100, 5),), asks=((101, 4),)):
    return BookSnapshotRecord(
        venue="v",
        trading_pair=PAIR,
        recv_ts_ns=BASE_NS + ms * MS,
        seq=seq,
        bids=_lv(bids),
        asks=_lv(asks),
    )


def _delta(ms, seq, bids=()):
    return BookDeltaRecord(
        venue="v",
        trading_pair=PAIR,
        recv_ts_ns=BASE_NS + ms * MS,
        seq=seq,
        bids=_lv(bids),
        asks=(),
    )


def _write(path: Path, records, session_id: str | None = None) -> Path:
    extra = {"session_id": session_id} if session_id is not None else {}
    header = TapeHeader(created_ts_ns=BASE_NS + next(_created), extra=extra)
    with TapeWriter(path, header) as writer:
        for record in records:
            writer.write(record)
    return path


def _load(tmp_path, first, second, sid1=None, sid2=None):
    a = _write(tmp_path / "a.tape", first, sid1)
    b = _write(tmp_path / "b.tape", second, sid2)
    source = ReplayDataSource()
    source.add_tape(a)
    stats = source.add_tape(b)
    book = SimulatedOrderBook(PAIR)
    for event in source.events():
        apply_replay_event(event, {PAIR: book})
    return stats, book


_FIRST = [_snap(1, 1), _delta(2, 2, [(100, 6)]), _delta(3, 3, [(100, 7)])]


class TestSameSession:
    def test_same_id_seq_jump_is_cross_file_gap_not_break(self, tmp_path):
        stats, _ = _load(tmp_path, _FIRST, [_delta(10, 7, [(100, 9)])], SID_A, SID_A)
        assert stats.session_breaks == 0
        assert stats.gaps_total == 1
        assert stats.gaps[0].gap_kind == "seq_cross_file"
        assert stats.book_resets == 1

    def test_same_id_seq_restart_at_one_is_not_a_break(self, tmp_path):
        stats, _ = _load(tmp_path, _FIRST, [_snap(10, 1, [(90, 1)], [(91, 2)])], SID_A, SID_A)
        assert stats.session_breaks == 0
        assert stats.stale_records_dropped == 0
        assert stats.gaps_total == 1


class TestDifferentSession:
    def test_different_id_with_continuous_seq_is_a_break(self, tmp_path):
        stats, book = _load(tmp_path, _FIRST, [_snap(10, 4, [(90, 1)], [(91, 2)])], SID_A, SID_B)
        assert stats.session_breaks == 1
        assert stats.gaps_total == 0
        assert stats.book_resets == 1
        assert book.get_depth(TradeType.BUY, 10) == [(D(90), D(1))]
        assert book.get_depth(TradeType.SELL, 10) == [(D(91), D(2))]

    def test_old_session_file_overlapping_new_session_is_stale(self, tmp_path):
        a1 = _write(tmp_path / "a1.tape", [_snap(1, 1)], SID_A)
        b1 = _write(tmp_path / "b1.tape", [_snap(10, 1, [(90, 1)], [(91, 2)])], SID_B)
        a2 = _write(tmp_path / "a2.tape", [_snap(12, 2)], SID_A)
        source = ReplayDataSource()
        source.add_tape(a1, b1)
        stats = source.add_tape(a2)
        book = SimulatedOrderBook(PAIR)
        for event in source.events():
            apply_replay_event(event, {PAIR: book})

        assert stats.session_breaks == 1
        assert stats.stale_records_dropped == 1
        assert book.get_depth(TradeType.BUY, 10) == [(D(90), D(1))]
        assert book.get_depth(TradeType.SELL, 10) == [(D(91), D(2))]


class TestLegacyFallback:
    def test_legacy_restart_is_a_break(self, tmp_path):
        stats, _ = _load(tmp_path, _FIRST, [_snap(10, 1, [(90, 1)], [(91, 2)])])
        assert stats.session_breaks == 1
        assert stats.gaps_total == 0

    def test_legacy_jump_is_a_gap(self, tmp_path):
        stats, _ = _load(tmp_path, _FIRST, [_delta(10, 7, [(100, 9)])])
        assert stats.session_breaks == 0
        assert stats.gaps[0].gap_kind == "seq_cross_file"

    def test_legacy_then_id_uses_heuristic(self, tmp_path):
        restart, _ = _load(tmp_path, _FIRST, [_snap(10, 1)], None, SID_A)
        assert restart.session_breaks == 1

    def test_legacy_then_id_jump_is_gap(self, tmp_path):
        jump, _ = _load(tmp_path, _FIRST, [_delta(10, 7, [(100, 9)])], None, SID_A)
        assert jump.session_breaks == 0
        assert jump.gaps_total == 1

    def test_id_then_legacy_uses_heuristic(self, tmp_path):
        stats, _ = _load(tmp_path, _FIRST, [_snap(10, 1)], SID_A, None)
        assert stats.session_breaks == 1

    def test_id_then_legacy_continuous_is_no_event(self, tmp_path):
        stats, _ = _load(tmp_path, _FIRST, [_delta(10, 4, [(100, 9)])], SID_A, None)
        assert stats.session_breaks == 0
        assert stats.gaps_total == 0

    def test_empty_string_id_is_legacy(self, tmp_path):
        # Equal non-empty ids would never break; equal empty ids behave as legacy (heuristic).
        stats, _ = _load(tmp_path, _FIRST, [_snap(10, 1)], "", "")
        assert stats.session_breaks == 1
