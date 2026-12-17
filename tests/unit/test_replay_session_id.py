"""Session breaks from the tape header ``session_id``, with seq heuristics for legacy tapes."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from data_type_primitives.order_book import OrderBookEntry
from data_type_primitives.tape import (
    BookDeltaRecord,
    BookSnapshotRecord,
    QuoteRecord,
    TapeHeader,
    TapeWriter,
)

from market_simulator.core.types import TradeType
from market_simulator.replay.replay_source import ReplayDataSource, apply_replay_event
from market_simulator.replay.tape_adapter import (
    LoadedTape,
    TapeReplayStats,
    load_tape,
    replay_events,
)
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
        with pytest.raises(ValueError, match="concurrent recorders"):
            source.add_tape(a2)

    def test_concurrent_interleaved_sessions_raise_naming_pair_ids_and_files(self, tmp_path):
        a1 = _write(tmp_path / "a1.tape", [_snap(1, 1)], SID_A)
        b1 = _write(tmp_path / "b1.tape", [_snap(10, 1)], SID_B)
        a2 = _write(tmp_path / "a2.tape", [_snap(12, 2)], SID_A)
        b2 = _write(tmp_path / "b2.tape", [_snap(14, 2)], SID_B)
        with pytest.raises(ValueError, match="concurrent recorders") as exc:
            ReplayDataSource().add_tape(a1, b1, a2, b2)
        message = str(exc.value)
        for needle in (PAIR, SID_A, SID_B, "a1.tape", "b2.tape"):
            assert needle in message

    def test_equal_timestamp_at_session_boundary_raises(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_snap(1, 1), _snap(5, 2)], SID_A)
        b = _write(tmp_path / "b.tape", [_snap(5, 1)], SID_B)
        with pytest.raises(ValueError, match="concurrent recorders"):
            ReplayDataSource().add_tape(a, b)

    def test_sequential_sessions_with_files_created_out_of_order(self, tmp_path):
        b = _write(tmp_path / "b.tape", [_snap(10, 1, [(90, 1)], [(91, 2)])], SID_B)
        a = _write(tmp_path / "a.tape", _FIRST, SID_A)
        source = ReplayDataSource()
        stats = source.add_tape(b, a)
        book = SimulatedOrderBook(PAIR)
        for event in source.events():
            apply_replay_event(event, {PAIR: book})

        assert stats.session_breaks == 1
        assert stats.gaps_total == 0
        assert stats.stale_records_dropped == 0
        assert stats.book_resets == 1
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

    def test_whitespace_id_is_legacy(self, tmp_path):
        stats, _ = _load(tmp_path, _FIRST, [_snap(10, 1)], " ", " ")
        assert stats.session_breaks == 1

    def test_legacy_between_two_ids_uses_heuristic_for_whole_pair(self, tmp_path):
        a = _write(tmp_path / "a.tape", _FIRST, SID_A)
        legacy = _write(tmp_path / "l.tape", [_snap(10, 1)])
        b = _write(tmp_path / "b.tape", [_snap(20, 2)], SID_B)
        source = ReplayDataSource()
        stats = source.add_tape(a, legacy, b)
        # Only the legacy seq restart breaks; B's different id is ignored (seq 2 continues).
        assert stats.session_breaks == 1
        assert stats.gaps_total == 0

    def test_mixed_pair_overlapping_ids_does_not_raise(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_snap(1, 1), _snap(12, 2)], SID_A)
        legacy = _write(tmp_path / "l.tape", [_snap(5, 3)])
        b = _write(tmp_path / "b.tape", [_snap(10, 4)], SID_B)
        stats = ReplayDataSource().add_tape(a, legacy, b)
        assert stats.session_breaks == 0


def _eth(ms, seq):
    return BookSnapshotRecord(
        venue="v",
        trading_pair="ETH-USDT",
        recv_ts_ns=BASE_NS + ms * MS,
        seq=seq,
        bids=_lv([(10, 1)]),
        asks=_lv([(11, 1)]),
    )


class TestPairsIndependent:
    def test_session_pair_and_mixed_pair_decided_separately(self, tmp_path):
        f1 = _write(tmp_path / "f1.tape", [_snap(1, 1), _eth(1, 1)], SID_A)
        f2 = _write(tmp_path / "f2.tape", [_snap(10, 2)], SID_B)
        f3 = _write(tmp_path / "f3.tape", [_eth(10, 2)])
        stats = ReplayDataSource().add_tape(f1, f2, f3)
        # PAIR: every file has an id, so B's id is a break. ETH: mixed, continuous seq, no event.
        assert stats.session_breaks == 1
        assert stats.gaps_total == 0

    def test_overlap_in_mixed_pair_is_ignored_when_session_pair_is_disjoint(self, tmp_path):
        # PAIR sessions A (1..5) and B (10) are disjoint; ETH mixes an id file (1..12) with a
        # legacy file (10) whose ranges overlap. Only the ETH overlap is under test: it must
        # be ignored (no ValueError), so a rejection of it cannot be masked by PAIR.
        f1 = _write(
            tmp_path / "f1.tape",
            [_snap(1, 1), _eth(1, 1), _snap(5, 2), _eth(12, 4)],
            SID_A,
        )
        # Second named session also holds an ETH record inside A's ETH range (1..12).
        f2 = _write(tmp_path / "f2.tape", [_eth(8, 2), _snap(10, 3)], SID_B)
        f3 = _write(tmp_path / "f3.tape", [_eth(10, 3)])
        stats = ReplayDataSource().add_tape(f1, f2, f3)
        assert stats.session_breaks == 1  # PAIR's B session only

    def test_overlap_in_session_pair_still_raises(self, tmp_path):
        f1 = _write(tmp_path / "f1.tape", [_snap(1, 1), _snap(12, 2)], SID_A)
        f2 = _write(tmp_path / "f2.tape", [_snap(10, 1)], SID_B)
        with pytest.raises(ValueError, match=PAIR):
            ReplayDataSource().add_tape(f1, f2)


class TestReviewFixes:
    def test_m1_same_session_continuity_follows_merge_order_not_header_time(self, tmp_path):
        # Y is created first (older header) but holds the later records.
        y = _write(tmp_path / "y.tape", [_delta(20, 2, [(100, 8)])], SID_A)
        x = _write(tmp_path / "x.tape", [_snap(10, 1), _delta(11, 1, [(100, 7)])], SID_A)
        source = ReplayDataSource()
        source.add_tape(x)
        stats = source.add_tape(y)
        events = list(source.events())
        assert stats.gaps_total == 0
        assert stats.book_resets == 0
        assert stats.deltas == 2
        assert len(events) == 3

    def test_m1b_interleaved_same_session_files_report_gap_without_raising(self, tmp_path):
        y = _write(tmp_path / "y.tape", [_delta(20, 2, [(100, 8)]), _delta(25, 4)], SID_A)
        x = _write(
            tmp_path / "x.tape", [_snap(10, 1), _delta(11, 1), _delta(30, 3, [(100, 9)])], SID_A
        )
        source = ReplayDataSource()
        source.add_tape(x)
        stats = source.add_tape(y)
        list(source.events())
        assert stats.session_breaks == 0
        assert stats.gaps_total >= 1
        assert "seq_cross_file" in {g.gap_kind for g in stats.gaps}

    def test_m2_replay_events_snapshots_tapes_at_call_time(self, tmp_path):
        a = load_tape(_write(tmp_path / "a.tape", [_snap(1, 1)], SID_A))
        b = load_tape(_write(tmp_path / "b.tape", [_snap(10, 1)], SID_B))
        tapes = [a]
        events = replay_events(tapes)
        tapes.append(b)
        assert len(list(events)) == 1

    def test_l1_ids_differing_only_by_whitespace_are_distinct_sessions(self, tmp_path):
        a = load_tape(_write(tmp_path / "a.tape", [_snap(1, 1), _snap(12, 2)], "A"))
        b = load_tape(_write(tmp_path / "b.tape", [_snap(10, 1)], " A "))
        assert a.session_id == "A"
        assert b.session_id == " A "
        with pytest.raises(ValueError, match="concurrent recorders"):
            replay_events([a, b])

    def test_l2_pair_eff_range_is_min_max_per_pair(self, tmp_path):
        path = _write(
            tmp_path / "a.tape", [_snap(5, 1), _eth(3, 1), _snap(9, 2), _eth(20, 2)], SID_A
        )
        tape = load_tape(path)
        assert tape.pair_eff_range == {
            ("v", PAIR): (BASE_NS + 5 * MS, BASE_NS + 9 * MS),
            ("v", "ETH-USDT"): (BASE_NS + 5 * MS, BASE_NS + 20 * MS),
        }


def _quote(ms, seq):
    return QuoteRecord(
        venue="v",
        trading_pair=PAIR,
        recv_ts_ns=BASE_NS + ms * MS,
        seq=seq,
        bid_price=D(100),
        bid_size=D(5),
        ask_price=D(101),
        ask_size=D(4),
    )


def _run(source, *paths):
    stats = source.add_tape(*paths)
    events = list(source.events())
    return stats, events


class TestMergeOrderContinuity:
    def test_defect1_interleaved_files_no_gap_both_deltas_applied(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_quote(10, 1), _delta(30, 2, [(100, 8)])], SID_A)
        b = _write(tmp_path / "b.tape", [_delta(20, 1, [(100, 7)])], SID_A)
        stats, _ = _run(ReplayDataSource(), a, b)
        assert stats.gaps_total == 0
        assert stats.book_resets == 0
        assert stats.deltas == 2
        assert stats.deltas_dropped == 0

    def test_defect1_variant_other_file_registered_first(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_quote(10, 1), _delta(20, 1, [(100, 7)])], SID_A)
        b = _write(tmp_path / "b.tape", [_delta(30, 2, [(100, 8)])], SID_A)
        stats, _ = _run(ReplayDataSource(), b, a)
        assert stats.gaps_total == 0
        assert stats.book_resets == 0
        assert stats.deltas == 2

    def test_defect2_interleave_points_reported_and_delta_stream_invalidated(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_quote(5, 1), _delta(10, 1, [(100, 6)]), _delta(30, 2, [(100, 8)])],
            SID_A,
        )
        b = _write(tmp_path / "b.tape", [_delta(20, 3, [(100, 7)])], SID_A)
        c = _write(tmp_path / "c.tape", [_delta(40, 4, [(100, 9)])], SID_A)
        stats, _ = _run(ReplayDataSource(), a, b, c)
        assert [(g.gap_kind, g.record_kind, g.expected, g.got) for g in stats.gaps] == [
            ("seq_cross_file", "book_delta", 2, 3),
            ("seq_cross_file", "book_delta", 4, 2),
            ("seq_cross_file", "book_delta", 3, 4),
        ]
        assert [g.recv_ts_ns for g in stats.gaps] == [BASE_NS + n * MS for n in (20, 30, 40)]
        assert stats.book_resets == 1
        assert stats.deltas == 1
        assert stats.deltas_dropped == 3
        assert stats.session_breaks == 0

    def test_directly_built_loaded_tape_without_eff_range_has_no_keyerror(self, tmp_path):
        built = []
        for name, sid, ms in (("a", SID_A, 1), ("b", SID_B, 10)):
            loaded = load_tape(_write(tmp_path / f"{name}.tape", [_snap(ms, 1)], sid))
            built.append(
                LoadedTape(
                    loaded.created_ts_ns,
                    loaded.items,
                    loaded.first,
                    loaded.last,
                    loaded.pairs,
                    loaded.book_pairs,
                    sid,
                    loaded.path,
                )
            )
        assert built[0].pair_eff_range == load_tape(tmp_path / "a.tape").pair_eff_range
        stats = TapeReplayStats()
        assert len(list(replay_events(built, stats))) == 3
        assert stats.session_breaks == 1

    def test_interleaved_continuous_merge_has_no_reader_gap(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_snap(5, 1), _delta(10, 1, [(100, 6)]), _delta(30, 3, [(100, 8)])],
            SID_A,
        )
        b = _write(tmp_path / "b.tape", [_delta(20, 2, [(100, 7)])], SID_A)
        stats, _ = _run(ReplayDataSource(), a, b)
        assert (stats.gaps_total, stats.book_resets, stats.session_breaks) == (0, 0, 0)
        assert (stats.deltas, stats.deltas_dropped) == (3, 0)

    def test_interleaved_duplicate_seq_reports_each_gap_once(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_snap(5, 1), _delta(10, 1, [(100, 6)]), _delta(30, 3, [(100, 8)])],
            SID_A,
        )
        b = _write(tmp_path / "b.tape", [_delta(20, 1, [(100, 7)])], SID_A)
        stats, _ = _run(ReplayDataSource(), a, b)
        assert [(g.gap_kind, g.expected, g.got) for g in stats.gaps] == [
            ("seq_cross_file", 2, 1),
            ("seq_cross_file", 2, 3),
        ]
        assert [g.recv_ts_ns for g in stats.gaps] == [BASE_NS + n * MS for n in (20, 30)]
        assert stats.book_resets == 1

    def test_session_within_file_gap_reported_exactly_once(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_snap(5, 1), _delta(10, 1, [(100, 6)]), _delta(30, 3, [(100, 8)])],
            SID_A,
        )
        stats, _ = _run(ReplayDataSource(), a)
        assert [(g.gap_kind, g.expected, g.got) for g in stats.gaps] == [("seq", 2, 3)]
        assert stats.gaps[0].recv_ts_ns == BASE_NS + 30 * MS
        assert (stats.book_resets, stats.deltas, stats.deltas_dropped) == (1, 1, 1)

    def test_legacy_within_file_gap_keeps_reader_gap(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_snap(5, 1), _delta(10, 1, [(100, 6)]), _delta(30, 3, [(100, 8)])],
        )
        stats, _ = _run(ReplayDataSource(), a)
        assert [(g.gap_kind, g.expected, g.got) for g in stats.gaps] == [("seq", 2, 3)]
        assert stats.book_resets == 1

    def test_directly_built_blank_session_id_is_legacy(self, tmp_path):
        built = []
        for name, ms in (("a", 1), ("b", 10)):
            loaded = load_tape(_write(tmp_path / f"{name}.tape", [_snap(ms, 1 + (ms > 1))]))
            built.append(
                LoadedTape(
                    loaded.created_ts_ns,
                    loaded.items,
                    loaded.first,
                    loaded.last,
                    loaded.pairs,
                    loaded.book_pairs,
                    "  ",
                    loaded.path,
                )
            )
        assert [t.session_id for t in built] == [None, None]
        stats = TapeReplayStats()
        list(replay_events(built, stats))
        assert (stats.session_breaks, stats.gaps_total) == (0, 0)

    def test_legacy_pair_interleaved_files_stats_unchanged(self, tmp_path):
        x = _write(tmp_path / "x.tape", [_snap(1, 1), _delta(2, 2), _delta(30, 3)])
        y = _write(tmp_path / "y.tape", [_delta(20, 4)])
        source = ReplayDataSource()
        stats, events = _run(source, x, y)
        assert (stats.gaps_total, stats.session_breaks, stats.book_resets) == (0, 0, 0)
        assert (stats.snapshots, stats.deltas, stats.deltas_dropped) == (1, 3, 0)
        assert len(events) == 4
        assert [e.data["seq"] for e in events] == [1, 2, 4, 3]


def _vs(record, venue_seq):
    return record.model_copy(update={"venue_seq": venue_seq})


def _kinds(stats):
    return [(g.gap_kind, g.record_kind, g.expected, g.got) for g in stats.gaps]


class TestMergeOrderVenueSeq:
    def test_interleaved_files_continuous_in_merge_order_no_gap(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_vs(_snap(5, 1), 100), _vs(_delta(10, 2, [(100, 6)]), 101), _vs(_delta(30, 4), 103)],
            SID_A,
        )
        b = _write(tmp_path / "b.tape", [_vs(_delta(20, 3, [(100, 7)]), 102)], SID_A)
        stats, _ = _run(ReplayDataSource(), a, b)
        assert (stats.gaps_total, stats.book_resets) == (0, 0)
        assert (stats.deltas, stats.deltas_dropped) == (3, 0)

    def test_real_venue_seq_gap_in_merge_order_reports_once_and_invalidates(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_vs(_snap(5, 1), 100), _vs(_delta(10, 2, [(100, 6)]), 101)],
            SID_A,
        )
        b = _write(tmp_path / "b.tape", [_vs(_delta(20, 3, [(100, 7)]), 103)], SID_A)
        stats, _ = _run(ReplayDataSource(), a, b)
        assert _kinds(stats) == [("venue_seq", "book_delta", 102, 103)]
        assert (stats.book_resets, stats.deltas, stats.deltas_dropped) == (1, 1, 1)

    def test_snapshot_rebaselines_and_missing_venue_seq_clears_baseline(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [
                _vs(_snap(1, 1), 100),
                _vs(_delta(2, 1, [(100, 6)]), 101),
                _vs(_snap(3, 2), 500),
                _vs(_delta(4, 2, [(100, 7)]), 501),
                _vs(_delta(5, 3, [(100, 8)]), None),
                _vs(_delta(6, 4, [(100, 9)]), 900),
            ],
            SID_A,
        )
        stats, _ = _run(ReplayDataSource(), a)
        assert stats.gaps_total == 0
        assert (stats.book_resets, stats.deltas_dropped) == (0, 0)

    def test_new_epoch_starts_fresh_venue_seq_baseline(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_vs(_snap(1, 1), 100), _vs(_delta(2, 2), 101)], SID_A)
        b = _write(tmp_path / "b.tape", [_vs(_snap(10, 3), 7), _vs(_delta(11, 4), 8)], SID_B)
        stats, _ = _run(ReplayDataSource(), a, b)
        assert stats.gaps_total == 0
        assert stats.session_breaks == 1

    def test_legacy_pair_keeps_reader_venue_seq_gap(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_vs(_snap(5, 1), 100), _vs(_delta(10, 2, [(100, 6)]), 101), _vs(_delta(30, 3), 103)],
        )
        stats, _ = _run(ReplayDataSource(), a)
        assert _kinds(stats) == [("venue_seq", "book_delta", 102, 103)]
        assert stats.book_resets == 1

    def test_out_of_order_stays_per_file_reader_gap_for_session_pair(self, tmp_path):
        a = _write(
            tmp_path / "a.tape",
            [_snap(5, 1), _delta(30, 2, [(100, 6)]), _delta(20, 3, [(100, 7)])],
            SID_A,
        )
        stats, _ = _run(ReplayDataSource(), a)
        assert _kinds(stats) == [
            ("out_of_order", "book_delta", BASE_NS + 30 * MS, BASE_NS + 20 * MS)
        ]
        assert stats.book_resets == 1

    def test_cross_file_interleave_is_not_out_of_order(self, tmp_path):
        a = _write(tmp_path / "a.tape", [_snap(5, 1), _delta(30, 3, [(100, 7)])], SID_A)
        b = _write(tmp_path / "b.tape", [_delta(20, 2, [(100, 6)])], SID_A)
        stats, _ = _run(ReplayDataSource(), a, b)
        assert stats.gaps_by_gap_kind["out_of_order"] == 0
