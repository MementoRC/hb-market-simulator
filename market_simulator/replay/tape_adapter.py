"""Adapter from hb-tape recordings (data_type_primitives.tape) to ReplayEvent streams.

Ordering: each file is mapped once (``load_tape``, per-file gap detection, per-file running
max of ``recv_ts_ns``) and the cached per-file streams are merged by effective ts, then file
registration order, then position in file. ``seq`` is assigned per
``(venue, trading_pair, kind)`` stream, so it is NOT comparable across kinds and events must
never be re-sorted across kinds by ``seq``; it is carried only for diagnostics.

Quotes (L1) become one-level-per-side ORDER_BOOK_SNAPSHOT events (``data["source"] ==
"quote"``) and count as snapshots for validity.

Gap resync: per ``(venue, trading_pair)`` the book is INVALID from the start until the first
snapshot. A gap on a book stream (``book_delta`` or ``book_snapshot``) invalidates it again.
A valid book that is invalidated also gets an empty ORDER_BOOK_SNAPSHOT event
(``data["reset_reason"] == "gap"``) so no stale depth stays visible or fillable until the next
snapshot. Deltas are dropped while the book is invalid; a snapshot re-validates it.
Trade-stream gaps are counted but never invalidate the book.

Session epochs: per ``(venue, pair)`` a session break resets the book before the triggering
record and starts a new epoch. The primary signal is the tape header ``extra["session_id"]``
(same id across a recorder process's rotated files; a different id is a break; the same id is
never a break, a seq discontinuity is then a gap). Legacy tapes (no id, or a mix of legacy and
id files) fall back to the seq heuristic (seq restarts at 1; see ``_classify``). Records
tagged with an older epoch (overlapping files of the previous session) are dropped and counted
in ``stale_records_dropped``; they never touch the book or trigger fills.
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


def load_tape(path: str | Path) -> LoadedTape:
    """Read one tape file (gap detection is per file) into a cacheable ``LoadedTape``."""
    reader = TapeReader(path)
    items: list[tuple[int, TapeRecord | TapeGap]] = []
    first: dict[_StreamKey, tuple[int, int]] = {}
    last: dict[_StreamKey, int] = {}
    eff: int | None = None
    for item in reader.read(emit_gaps=True):
        if isinstance(item, TapeGap):
            items.append((item.recv_ts_ns if eff is None else max(eff, item.recv_ts_ns), item))
            continue
        eff = item.recv_ts_ns if eff is None else max(eff, item.recv_ts_ns)
        key = item.stream_key
        first.setdefault(key, (item.seq, len(items)))
        last[key] = item.seq
        items.append((eff, item))
    book_types = (BookSnapshotRecord, BookDeltaRecord, QuoteRecord)
    pairs = frozenset(k[1] for k in first)
    book_pairs = frozenset(item.trading_pair for _, item in items if isinstance(item, book_types))
    extra = reader.header.extra
    session_id = (extra.get(SESSION_ID_KEY) if extra else None) or None
    return LoadedTape(
        reader.header.created_ts_ns, items, first, last, pairs, book_pairs, session_id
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


def _pair_mode(sid: str | None, last_sid: str | None, known: dict[str, int]) -> str:
    """How a file's session id relates to a pair's previous file.

    ``"legacy"``: either side lacks an id (heuristics apply); ``"same"``: same recorder
    session; ``"break"``: a new session; ``"return"``: a session already seen for the pair
    (an older, overlapping file; its records are stale).
    """
    if sid is None or last_sid is None:
        return "legacy"
    if sid == last_sid:
        return "same"
    return "return" if sid in known else "break"


def _boundaries(
    tapes: Sequence[LoadedTape],
) -> tuple[dict[tuple[int, int], list[_Boundary]], dict[int, dict[_PairKey, int]]]:
    """Cross-file seq checks and session epochs.

    Files are ordered by header ``created_ts_ns`` (then registration). Returns the boundaries
    keyed by ``(file, position)`` and each file's starting epoch per pair.
    """
    epoch: dict[_PairKey, int] = {}
    last: dict[_StreamKey, tuple[int, int]] = {}
    seen: set[_PairKey] = set()
    last_session: dict[_PairKey, str | None] = {}
    sessions: dict[_PairKey, dict[str, int]] = {}
    out: dict[tuple[int, int], list[_Boundary]] = {}
    starts: dict[int, dict[_PairKey, int]] = {}
    for i in sorted(range(len(tapes)), key=lambda n: (tapes[n].created_ts_ns, n)):
        tape = tapes[i]
        sid = tape.session_id
        starts[i] = dict(epoch)
        modes: dict[_PairKey, str] = {}
        for key, (seq, pos) in sorted(tape.first.items(), key=lambda kv: kv[1][1]):
            pair = (key[0], key[1])
            first_of_pair = pair not in modes
            if first_of_pair:
                modes[pair] = _pair_mode(sid, last_session.get(pair), sessions.get(pair, {}))
            mode = modes[pair]
            if mode == "return":
                # Older session of the pair resurfacing: keep its epoch so it is dropped as stale.
                starts[i][pair] = sessions[pair][cast("str", sid)]
                continue
            prev = last.get(key)
            cur = epoch.get(pair, 0)
            if mode == "break" and first_of_pair:
                verdict: str | None = "break"
            else:
                verdict = _classify(
                    seq,
                    prev,
                    cur,
                    first_of_pair=first_of_pair and mode == "legacy",
                    seen=pair in seen,
                )
                if verdict == "break" and mode != "legacy":
                    verdict = "gap"  # same recorder session: a seq restart is never a break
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
            if modes[pair] != "return":
                last[key] = (last_seq, epoch.get(pair, 0))
            seen.add(pair)
        for pair, mode in modes.items():
            if mode == "return":
                continue
            last_session[pair] = sid
            if sid is not None:
                sessions.setdefault(pair, {}).setdefault(sid, epoch.get(pair, 0))
    return out, starts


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

    def _stale(self, venue: str, pair: str, epoch: int) -> bool:
        """True once a newer session epoch has started for the pair."""
        return epoch < self.epoch.get((venue, pair), 0)

    def _invalidate(
        self, g: TapeGap | _Boundary, eff: int, *, force: bool = False
    ) -> list[ReplayEvent]:
        key = (g.venue, g.trading_pair)
        if (force or g.record_kind in _BOOK_KINDS) and key in self.valid:
            self.valid.discard(key)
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
                    cast("Any", "seq_cross_file"),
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
            return [_event(item, ReplayEventType.ORDER_BOOK_SNAPSHOT, data, eff)]
        if isinstance(item, QuoteRecord):
            self.valid.add(key)
            self.seen_snapshot.add(key)
            stats.quotes += 1
            data = _common(item, eff)
            data["bids"] = [(item.bid_price, item.bid_size)] if item.bid_size > 0 else []
            data["asks"] = [(item.ask_price, item.ask_size)] if item.ask_size > 0 else []
            data["source"] = "quote"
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
    is per file (done at load); cross-file seq continuity is checked between consecutive
    files ordered by header ``created_ts_ns`` (see ``ReplayDataSource.add_tape``). Session
    breaks are detected from the header ``session_id`` (primary); the seq heuristic is the
    fallback for legacy tapes.
    """
    replayer = _Replayer(stats if stats is not None else TapeReplayStats())
    bounds, starts = _boundaries(tapes)
    merged = heapq.merge(
        *(_keyed(i, t, bounds, starts[i]) for i, t in enumerate(tapes)), key=lambda x: x[:4]
    )
    for eff, _, _, _, item, epoch in merged:
        if isinstance(item, _Boundary):
            yield from replayer.boundary(item, eff)
        elif isinstance(item, TapeGap):
            yield from replayer.gap(item, eff, epoch)
        else:
            yield from replayer.record(cast("TapeRecord", item), eff, epoch)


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
