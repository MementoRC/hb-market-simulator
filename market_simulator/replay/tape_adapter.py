"""Adapter from hb-tape recordings (data_type_primitives.tape) to ReplayEvent streams.

Ordering: each file is mapped once (``load_tape``, per-file gap detection, per-file running
max of ``recv_ts_ns``) and the cached per-file streams are merged by effective ts, then file
registration order, then position in file. ``seq`` is assigned per
``(venue, trading_pair, kind)`` stream, so it is NOT comparable across kinds and events must
never be re-sorted across kinds by ``seq``; it is carried only for diagnostics.

Quotes (L1) become one-level-per-side ORDER_BOOK_SNAPSHOT events (``data["source"] ==
"quote"``) and count as snapshots for validity. On a quote-only stream the event is a full L1
replacement. When the pair already holds snapshot depth, a quote updates only the top of
the book: it sets the quoted level, drops bids above the new best bid and asks below the new
best ask, and keeps deeper levels (the event carries the merged book).

Gap resync: per ``(venue, trading_pair)`` the book is INVALID from the start until the first
snapshot. A gap on a book stream (``book_delta`` or ``book_snapshot``) invalidates it again.
A valid book that is invalidated also gets an empty ORDER_BOOK_SNAPSHOT event
(``data["reset_reason"] == "gap"``) so no stale depth stays visible or fillable until the next
snapshot. Deltas are dropped while the book is invalid; a snapshot re-validates it.
Trade-stream gaps are counted but never invalidate the book.

Session epochs: per ``(venue, pair)`` a session break resets the book before the triggering
record and starts a new epoch. Rules: one recorder session per pair at a time. If every file
containing the pair has a header ``extra["session_id"]`` (blank/whitespace = legacy), the pair
is in session mode: each id is one session (same id across rotated files; a seq discontinuity
inside a session, including a restart at 1, is a gap, never a break), sessions are ordered by
time range, and each later session's first record is a break. Sessions whose time ranges
overlap (ties included) raise ``ValueError``. Legacy pairs, and pairs mixing legacy and id
files, ignore ids and use the seq heuristic (seq restarts at 1; see ``_classify``).
Tapes written by hb-market-recorder >= 0.1.2 carry ``header.extra["session_id"]``; older tapes
have no such key and take the legacy path.

Session-mode cross-file seq continuity is checked in final merge order per
``(venue, pair, kind, epoch)`` stream (``_SessionContinuity``): when the file changes and seq
is not previous + 1, a ``seq_cross_file`` gap is reported before the record.
"""

from __future__ import annotations

import heapq
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from data_type_primitives.tape import (
    BookDeltaRecord,
    BookSnapshotRecord,
    QuoteRecord,
    TapeGap,
    TapeReader,
    TradeRecord,
    ns_to_seconds,
)

if TYPE_CHECKING:
    from data_type_primitives.tape.records import TapeRecord

from market_simulator.replay.data_types import ReplayEvent, ReplayEventType

_BOOK_KINDS = ("book_delta", "book_snapshot")
SESSION_ID_KEY = "session_id"


@dataclass
class TapeReplayStats:
    """Counters describing what the adapter emitted, dropped and detected."""

    gaps: list[TapeGap] = field(default_factory=list)
    gaps_by_gap_kind: Counter[str] = field(default_factory=Counter)
    gaps_by_record_kind: Counter[str] = field(default_factory=Counter)
    snapshots: int = 0
    deltas: int = 0
    trades: int = 0
    quotes: int = 0
    session_breaks: int = 0
    deltas_dropped: int = 0
    deltas_dropped_before_first_snapshot: int = 0
    book_resets: int = 0
    stale_records_dropped: int = 0

    @property
    def gaps_total(self) -> int:
        return len(self.gaps)


def _levels(levels: tuple) -> list[tuple[Decimal, Decimal]]:
    return [(entry.price, entry.quantity) for entry in levels]


def _apply_diffs(side: dict, diffs: list[tuple[Decimal, Decimal]]) -> None:
    for price, qty in diffs:
        if qty > 0:
            side[price] = qty
        else:
            side.pop(price, None)


def _apply_quote_side(side: dict, price: Decimal, size: Decimal, *, is_bid: bool) -> None:
    """Set the quoted top level; drop only levels it makes stale (bids above, asks below)."""
    for p in [p for p in side if (p > price if is_bid else p < price)]:
        del side[p]
    side[price] = size


def _common(
    record: BookSnapshotRecord | BookDeltaRecord | TradeRecord | QuoteRecord, eff_ns: int
) -> dict:
    """Payload shared by all events; ``timestamp`` is the effective merge time.

    ``recv_ts_ns`` keeps the record's raw receive time (it may be older than ``eff_ns`` for
    a late, out-of-order record).
    """
    return {
        "trading_pair": record.trading_pair,
        "timestamp": ns_to_seconds(eff_ns),
        "venue": record.venue,
        "recv_ts_ns": record.recv_ts_ns,
        "exch_ts_ns": record.exch_ts_ns,
        "seq": record.seq,
        "venue_seq": record.venue_seq,
    }


def _event(
    record: BookSnapshotRecord | BookDeltaRecord | TradeRecord | QuoteRecord,
    event_type: ReplayEventType,
    data: dict,
    eff_ns: int,
) -> ReplayEvent:
    return ReplayEvent(
        timestamp=data["timestamp"],
        event_type=event_type,
        trading_pair=record.trading_pair,
        data=data,
        ts_ns=eff_ns,
        seq=record.seq,
    )


def _book_reset_event(gap: TapeGap | _Boundary, eff_ns: int) -> ReplayEvent:
    """Empty-book snapshot that wipes a pair's stale depth after a book-stream gap."""
    ts = ns_to_seconds(eff_ns)
    data = {
        "trading_pair": gap.trading_pair,
        "timestamp": ts,
        "venue": gap.venue,
        "recv_ts_ns": gap.recv_ts_ns,
        "bids": [],
        "asks": [],
        "reset_reason": "gap",
    }
    return ReplayEvent(
        timestamp=ts,
        event_type=ReplayEventType.ORDER_BOOK_SNAPSHOT,
        trading_pair=gap.trading_pair,
        data=data,
        ts_ns=eff_ns,
    )


_StreamKey = tuple[str, str, str]


@dataclass
class LoadedTape:
    """One tape file mapped once: ``(effective ns, record | gap)`` items plus seq bounds.

    ``effective ns`` is this file's own running max of ``recv_ts_ns``. ``first`` maps each
    stream key to ``(first seq, item position)``; ``last`` to its last seq.
    """

    created_ts_ns: int
    items: list[tuple[int, TapeRecord | TapeGap]]
    first: dict[_StreamKey, tuple[int, int]]
    last: dict[_StreamKey, int]
    pairs: frozenset[str] = frozenset()
    book_pairs: frozenset[str] = frozenset()
    session_id: str | None = None
    path: str = ""
    pair_eff_range: dict[tuple[str, str], tuple[int, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalize a blank session id to ``None``; derive pair ranges when not supplied."""
        if self.session_id is not None and not self.session_id.strip():
            self.session_id = None
        if self.pair_eff_range:
            return
        for eff, item in self.items:
            if isinstance(item, TapeGap):
                continue
            pair_key = (item.venue, item.trading_pair)
            lo, hi = self.pair_eff_range.get(pair_key, (eff, eff))
            self.pair_eff_range[pair_key] = (min(lo, eff), max(hi, eff))


_PairKey = tuple[str, str]


@dataclass(frozen=True)
class _Boundary:
    """Cross-file seq discontinuity, positioned before the first record of its stream.

    ``epoch`` is the pair's session epoch from this point on (incremented by a break).
    """

    venue: str
    trading_pair: str
    record_kind: str
    expected: int
    got: int
    recv_ts_ns: int
    session_break: bool
    epoch: int
    gap_kind: str = "seq_cross_file"


def load_tape(path: str | Path) -> LoadedTape:
    """Read one tape file (gap detection is per file) into a cacheable ``LoadedTape``."""
    reader = TapeReader(path)
    items: list[tuple[int, TapeRecord | TapeGap]] = []
    first: dict[_StreamKey, tuple[int, int]] = {}
    last: dict[_StreamKey, int] = {}
    eff_range: dict[_PairKey, tuple[int, int]] = {}
    eff: int | None = None
    for item in reader.read(emit_gaps=True):
        if isinstance(item, TapeGap):
            items.append((item.recv_ts_ns if eff is None else max(eff, item.recv_ts_ns), item))
            continue
        eff = item.recv_ts_ns if eff is None else max(eff, item.recv_ts_ns)
        pair_key = (item.venue, item.trading_pair)
        lo, hi = eff_range.get(pair_key, (eff, eff))
        eff_range[pair_key] = (min(lo, eff), max(hi, eff))
        key = item.stream_key
        first.setdefault(key, (item.seq, len(items)))
        last[key] = item.seq
        items.append((eff, item))
    book_types = (BookSnapshotRecord, BookDeltaRecord, QuoteRecord)
    pairs = frozenset(k[1] for k in first)
    book_pairs = frozenset(item.trading_pair for _, item in items if isinstance(item, book_types))
    extra = reader.header.extra
    raw_id = extra.get(SESSION_ID_KEY) if extra else None
    session_id = raw_id if isinstance(raw_id, str) and raw_id.strip() else None
    return LoadedTape(
        reader.header.created_ts_ns,
        items,
        first,
        last,
        pairs,
        book_pairs,
        session_id,
        str(path),
        eff_range,
    )


def _classify(
    seq: int, prev: tuple[int, int] | None, cur: int, *, first_of_pair: bool, seen: bool
) -> str | None:
    """Return ``"break"``, ``"gap"`` or ``None`` for a stream's first seq in a file.

    RULE: ``prev + 1`` is continuous; ``seq == 1`` is a session break; anything else is a gap.
    A pair's first record in a file breaks on seq 1 whenever the pair has ANY history; a later
    stream breaks only against history from the current session epoch. ``prev`` is
    ``(last seq, epoch)``.
    """
    if prev is not None and seq == prev[0] + 1:
        return None
    if seq == 1 and (seen if first_of_pair else prev is not None and prev[1] == cur):
        return "break"
    if seq != 1 and prev is not None and prev[1] == cur:
        return "gap"
    return None


_Bounds = dict[tuple[int, int], list[_Boundary]]


def _session_pairs(tapes: Sequence[LoadedTape]) -> set[_PairKey]:
    """Pairs whose every file carries a session id (the rest use the legacy seq heuristic)."""
    ided: dict[_PairKey, bool] = {}
    for tape in tapes:
        for key in tape.first:
            pair = (key[0], key[1])
            ided[pair] = ided.get(pair, True) and tape.session_id is not None
    return {pair for pair, ok in ided.items() if ok}


def _pair_first(tape: LoadedTape, pair: _PairKey) -> tuple[_StreamKey, int, int]:
    """``(stream key, seq, position)`` of the pair's first record in a file (by position)."""
    key, (seq, pos) = min(
        ((k, v) for k, v in tape.first.items() if (k[0], k[1]) == pair), key=lambda kv: kv[1][1]
    )
    return key, seq, pos


def _session_order(tapes: Sequence[LoadedTape], pair: _PairKey) -> list[str]:
    """Session ids of a pair ordered by start; ``ValueError`` if two sessions overlap.

    A session's range is the min/max effective merge ts of the pair's records over its files.
    The effective ts (not raw ``recv_ts_ns``) is what the merge orders by, so disjoint ranges
    guarantee every record of an earlier session merges before any record of a later one.
    """
    ranges: dict[str, tuple[int, int]] = {}
    files: dict[str, list[str]] = {}
    for tape in tapes:
        if pair not in tape.pair_eff_range:
            continue
        t_lo, t_hi = tape.pair_eff_range[pair]
        sid = cast("str", tape.session_id)
        lo, hi = ranges.get(sid, (t_lo, t_hi))
        ranges[sid] = (min(lo, t_lo), max(hi, t_hi))
        files.setdefault(sid, []).append(tape.path)
    order = sorted(ranges, key=lambda s: ranges[s])
    prev: str | None = None
    for sid in order:
        if prev is not None and ranges[sid][0] <= ranges[prev][1]:
            raise ValueError(
                f"Overlapping recorder sessions for {pair[0]} {pair[1]}: session {prev!r} "
                f"({', '.join(files[prev])}) and session {sid!r} ({', '.join(files[sid])}) "
                f"overlap in time; concurrent recorders on one pair are unsupported"
            )
        if prev is None or ranges[sid][1] > ranges[prev][1]:
            prev = sid
    return order


def _session_boundaries(
    tapes: Sequence[LoadedTape],
    pair: _PairKey,
    out: _Bounds,
    starts: dict[int, dict[_PairKey, int]],
) -> None:
    """Session-mode pair: epochs by session order; a break only at a later session's start."""
    order = _session_order(tapes, pair)
    epoch_of = {sid: n for n, sid in enumerate(order)}
    idxs = [i for i, t in enumerate(tapes) if any((k[0], k[1]) == pair for k in t.first)]
    first_eff = {i: (tapes[i].items[_pair_first(tapes[i], pair)[2]][0], i) for i in idxs}
    break_file: dict[str, int] = {}
    for i in idxs:
        sid = cast("str", tapes[i].session_id)
        if sid not in break_file or first_eff[i] < first_eff[break_file[sid]]:
            break_file[sid] = i

    # Cross-file continuity is NOT precomputed here: it is checked in actual merge order
    # (see ``_SessionContinuity``).
    for i in idxs:
        tape = tapes[i]
        sid = cast("str", tape.session_id)
        cur = epoch_of[sid]
        starts[i][pair] = cur
        first_key, first_seq, first_pos = _pair_first(tape, pair)
        if cur > 0 and break_file[sid] == i:
            out.setdefault((i, first_pos), []).append(
                _Boundary(
                    first_key[0],
                    first_key[1],
                    first_key[2],
                    1,
                    first_seq,
                    tape.items[first_pos][1].recv_ts_ns,
                    session_break=True,
                    epoch=cur,
                )
            )


class _SessionContinuity:
    """Cross-file seq continuity for session-mode pairs, checked in final merge order."""

    def __init__(self, session_pairs: frozenset[_PairKey]) -> None:
        self.session_pairs = session_pairs
        self.prev: dict[tuple[str, str, str, int], tuple[int, int]] = {}
        self.last_vseq: dict[tuple[str, str, int], int] = {}

    def check(self, item: TapeRecord, file_idx: int, epoch: int) -> _Boundary | None:
        """Return a gap boundary when seq is not the merged predecessor's + 1.

        The kind is ``seq_cross_file`` when the file differs from the predecessor's, else
        ``seq`` (the reader's within-file kind, which is suppressed for session-mode pairs).
        """
        if (item.venue, item.trading_pair) not in self.session_pairs:
            return None
        key = (item.venue, item.trading_pair, item.stream_key[2], epoch)
        prev = self.prev.get(key)
        self.prev[key] = (item.seq, file_idx)
        if prev is None or item.seq == prev[0] + 1:
            return None
        return _Boundary(
            item.venue,
            item.trading_pair,
            key[2],
            prev[0] + 1,
            item.seq,
            item.recv_ts_ns,
            session_break=False,
            epoch=epoch,
            gap_kind="seq" if prev[1] == file_idx else "seq_cross_file",
        )

    def check_venue_seq(self, item: TapeRecord, epoch: int) -> _Boundary | None:
        """Return a ``venue_seq`` gap boundary using the reader's rule on merge-order predecessors.

        Per ``(venue, pair, epoch)`` across snapshots and deltas: a delta must carry the previous
        book record's ``venue_seq`` + 1; a snapshot never gaps and re-baselines; a delta with no
        baseline is unchecked; a book record without ``venue_seq`` clears the baseline.
        """
        if (item.venue, item.trading_pair) not in self.session_pairs:
            return None
        if item.kind not in ("book_snapshot", "book_delta"):
            return None
        key = (item.venue, item.trading_pair, epoch)
        vseq = item.venue_seq
        if vseq is None:
            self.last_vseq.pop(key, None)
            return None
        last = self.last_vseq.get(key)
        self.last_vseq[key] = vseq
        if item.kind != "book_delta" or last is None or vseq == last + 1:
            return None
        return _Boundary(
            item.venue,
            item.trading_pair,
            item.kind,
            last + 1,
            vseq,
            item.recv_ts_ns,
            session_break=False,
            epoch=epoch,
            gap_kind="venue_seq",
        )


def _boundaries(
    tapes: Sequence[LoadedTape],
) -> tuple[_Bounds, dict[int, dict[_PairKey, int]], frozenset[_PairKey]]:
    """Cross-file seq checks and session epochs.

    Pairs where every file has a session id use session mode (epochs from session order; see
    ``_session_boundaries``; overlapping sessions raise ``ValueError``). All other pairs use
    the seq heuristic over files ordered by header ``created_ts_ns`` (then registration).
    Returns the boundaries keyed by ``(file, position)`` and each file's starting epoch per
    pair.
    """
    session_pairs = _session_pairs(tapes)
    epoch: dict[_PairKey, int] = {}
    last: dict[_StreamKey, tuple[int, int]] = {}
    seen: set[_PairKey] = set()
    out: _Bounds = {}
    starts: dict[int, dict[_PairKey, int]] = {}
    for i in sorted(range(len(tapes)), key=lambda n: (tapes[n].created_ts_ns, n)):
        tape = tapes[i]
        starts[i] = dict(epoch)
        firsts: set[_PairKey] = set()
        for key, (seq, pos) in sorted(tape.first.items(), key=lambda kv: kv[1][1]):
            pair = (key[0], key[1])
            first_of_pair = pair not in firsts
            firsts.add(pair)
            if pair in session_pairs:
                continue
            prev = last.get(key)
            cur = epoch.get(pair, 0)
            verdict = _classify(seq, prev, cur, first_of_pair=first_of_pair, seen=pair in seen)
            if verdict is None:
                continue
            is_break = verdict == "break"
            if is_break:
                cur += 1
                epoch[pair] = cur
            out.setdefault((i, pos), []).append(
                _Boundary(
                    key[0],
                    key[1],
                    key[2],
                    prev[0] + 1 if prev is not None else 1,
                    seq,
                    tape.items[pos][1].recv_ts_ns,
                    session_break=is_break,
                    epoch=cur,
                )
            )
        for key, last_seq in tape.last.items():
            pair = (key[0], key[1])
            if pair not in session_pairs:
                last[key] = (last_seq, epoch.get(pair, 0))
                seen.add(pair)
    for pair in sorted(session_pairs):
        _session_boundaries(tapes, pair, out, starts)
    return out, starts, frozenset(session_pairs)


def _keyed(
    idx: int,
    tape: LoadedTape,
    bounds: dict[tuple[int, int], list[_Boundary]],
    start_epochs: dict[_PairKey, int],
) -> Iterator[tuple[int, int, int, int, object, int]]:
    """Yield ``(eff, file, pos, order, item | boundary, epoch)``; epoch tags the session."""
    cur = dict(start_epochs)
    for pos, (eff, item) in enumerate(tape.items):
        for boundary in bounds.get((idx, pos), ()):
            if boundary.session_break:
                cur[(boundary.venue, boundary.trading_pair)] = boundary.epoch
            yield eff, idx, pos, 0, boundary, boundary.epoch
        yield eff, idx, pos, 1, item, cur.get((item.venue, item.trading_pair), 0)


class _Replayer:
    """Applies book validity over the merged multi-file stream and builds ReplayEvents."""

    def __init__(self, stats: TapeReplayStats) -> None:
        self.stats = stats
        self.valid: set[tuple[str, str]] = set()
        self.seen_snapshot: set[tuple[str, str]] = set()
        self.epoch: dict[tuple[str, str], int] = {}
        # Snapshot-derived depth per pair, so a quote can update only the top of the book.
        self.depth: dict[tuple[str, str], tuple[dict, dict]] = {}

    def _stale(self, venue: str, pair: str, epoch: int) -> bool:
        """True once a newer session epoch has started for the pair."""
        return epoch < self.epoch.get((venue, pair), 0)

    def _invalidate(
        self, g: TapeGap | _Boundary, eff: int, *, force: bool = False
    ) -> list[ReplayEvent]:
        key = (g.venue, g.trading_pair)
        if (force or g.record_kind in _BOOK_KINDS) and key in self.valid:
            self.valid.discard(key)
            self.depth.pop(key, None)
            self.stats.book_resets += 1
            return [_book_reset_event(g, max(eff, g.recv_ts_ns))]
        return []

    def gap(self, gap: TapeGap, eff: int, epoch: int) -> list[ReplayEvent]:
        self._count_gap(gap)
        if self._stale(gap.venue, gap.trading_pair, epoch):
            return []
        return self._invalidate(gap, eff)

    def _count_gap(self, gap: TapeGap) -> None:
        self.stats.gaps.append(gap)
        self.stats.gaps_by_gap_kind[gap.gap_kind] += 1
        self.stats.gaps_by_record_kind[gap.record_kind] += 1

    def boundary(self, b: _Boundary, eff: int) -> list[ReplayEvent]:
        if b.session_break:
            self.stats.session_breaks += 1
        else:
            self._count_gap(
                TapeGap(
                    b.venue,
                    b.trading_pair,
                    b.record_kind,
                    cast("Any", b.gap_kind),
                    b.expected,
                    b.got,
                    b.recv_ts_ns,
                )
            )
        if self._stale(b.venue, b.trading_pair, b.epoch):
            return []
        if not b.session_break:
            return self._invalidate(b, eff)
        # A restart on ANY stream (e.g. a trade before the first fresh quote) drops the
        # previous session's book, including quote-built L1 depth, until a fresh snapshot/quote.
        self.epoch[(b.venue, b.trading_pair)] = b.epoch
        return self._invalidate(b, eff, force=True)

    def record(self, item: TapeRecord, eff: int, epoch: int) -> list[ReplayEvent]:
        key = (item.venue, item.trading_pair)
        stats = self.stats
        if self._stale(item.venue, item.trading_pair, epoch):
            stats.stale_records_dropped += 1
            return []
        if isinstance(item, BookSnapshotRecord):
            self.valid.add(key)
            self.seen_snapshot.add(key)
            stats.snapshots += 1
            data = _common(item, eff)
            data["bids"] = _levels(item.bids)
            data["asks"] = _levels(item.asks)
            self.depth[key] = (dict(data["bids"]), dict(data["asks"]))
            return [_event(item, ReplayEventType.ORDER_BOOK_SNAPSHOT, data, eff)]
        if isinstance(item, QuoteRecord):
            self.valid.add(key)
            self.seen_snapshot.add(key)
            stats.quotes += 1
            data = _common(item, eff)
            data["source"] = "quote"
            depth = self.depth.get(key)
            if depth is None:
                data["bids"] = [(item.bid_price, item.bid_size)] if item.bid_size > 0 else []
                data["asks"] = [(item.ask_price, item.ask_size)] if item.ask_size > 0 else []
            else:
                bids, asks = depth
                if item.bid_size > 0:
                    _apply_quote_side(bids, item.bid_price, item.bid_size, is_bid=True)
                if item.ask_size > 0:
                    _apply_quote_side(asks, item.ask_price, item.ask_size, is_bid=False)
                data["bids"] = list(bids.items())
                data["asks"] = list(asks.items())
            return [_event(item, ReplayEventType.ORDER_BOOK_SNAPSHOT, data, eff)]
        if isinstance(item, BookDeltaRecord):
            if key not in self.valid:
                stats.deltas_dropped += 1
                if key not in self.seen_snapshot:
                    stats.deltas_dropped_before_first_snapshot += 1
                return []
            stats.deltas += 1
            data = _common(item, eff)
            data["bid_diffs"] = _levels(item.bids)
            data["ask_diffs"] = _levels(item.asks)
            depth = self.depth.get(key)
            if depth is not None:
                _apply_diffs(depth[0], data["bid_diffs"])
                _apply_diffs(depth[1], data["ask_diffs"])
            return [_event(item, ReplayEventType.ORDER_BOOK_DIFF, data, eff)]
        stats.trades += 1
        data = _common(item, eff)
        data["price"] = item.price
        data["amount"] = item.size
        data["is_buyer_maker"] = item.side.name == "SELL"
        data["trade_id"] = item.trade_id
        data["book_authoritative"] = True
        return [_event(item, ReplayEventType.TRADE, data, eff)]


def replay_events(
    tapes: Sequence[LoadedTape], stats: TapeReplayStats | None = None
) -> Iterator[ReplayEvent]:
    """Merge already-loaded tapes by effective ts and apply book validity over the merge.

    Merge key: ``(effective ns, file registration order, position in file)``. Gap detection
    is per file (done at load). Session rules per ``(venue, pair)``, decided over ALL given
    tapes before any event is produced: when every file with the pair has a header
    ``session_id`` (blank = legacy), each id is one recorder session; a different id is a
    break, the same id never is (a seq discontinuity is a gap), and sessions whose time
    ranges overlap (ties included) raise ``ValueError`` (one recorder session per pair at a
    time). Otherwise (legacy or mixed) the seq heuristic applies, with cross-file continuity
    checked over files ordered by header ``created_ts_ns`` (see ``ReplayDataSource.add_tape``).

    Validation is eager: ``ValueError`` is raised by this call, not on first iteration.
    """
    tapes = tuple(tapes)
    bounds, starts, session_pairs = _boundaries(tapes)
    return _replay_merged(
        tapes, bounds, starts, stats if stats is not None else TapeReplayStats(), session_pairs
    )


def _replay_merged(
    tapes: Sequence[LoadedTape],
    bounds: _Bounds,
    starts: dict[int, dict[_PairKey, int]],
    stats: TapeReplayStats,
    session_pairs: frozenset[_PairKey] = frozenset(),
) -> Iterator[ReplayEvent]:
    replayer = _Replayer(stats)
    continuity = _SessionContinuity(session_pairs)
    merged = heapq.merge(
        *(_keyed(i, t, bounds, starts[i]) for i, t in enumerate(tapes)), key=lambda x: x[:4]
    )
    for eff, file_idx, _, _, item, epoch in merged:
        if isinstance(item, _Boundary):
            yield from replayer.boundary(item, eff)
        elif isinstance(item, TapeGap):
            # Session-mode seq continuity is single-sourced from the merged predecessor
            # (``_SessionContinuity``), as is venue_seq (reader checks it per file only);
            # out_of_order stays: it is a per-file recorder-delivery anomaly.
            if (
                item.gap_kind in ("seq", "venue_seq")
                and (item.venue, item.trading_pair) in session_pairs
            ):
                continue
            yield from replayer.gap(item, eff, epoch)
        else:
            record = cast("TapeRecord", item)
            cross = continuity.check(record, file_idx, epoch)
            if cross is not None:
                yield from replayer.boundary(cross, eff)
            vgap = continuity.check_venue_seq(record, epoch)
            if vgap is not None:
                yield from replayer.boundary(vgap, eff)
            yield from replayer.record(record, eff, epoch)


def iter_tape_events(
    *paths: str | Path,
    stats: TapeReplayStats | None = None,
) -> Iterator[ReplayEvent]:
    """Yield ReplayEvents from one or more tapes, merged by effective ``recv_ts_ns``.

    Event time (``ts_ns`` / ``timestamp``) is the effective merge time: the running max of
    ``recv_ts_ns`` within each file, so a late record is never replayed before records of
    its own file that were already yielded. The raw time stays in ``data["recv_ts_ns"]``.
    """
    return replay_events([load_tape(p) for p in paths], stats)
