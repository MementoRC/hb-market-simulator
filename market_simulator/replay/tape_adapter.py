"""Adapter from hb-tape recordings (data_type_primitives.tape) to ReplayEvent streams.

Ordering: events are yielded in ``merge_tapes`` order, i.e. by ``recv_ts_ns`` and then, for
equal ns, source order and file line order. ``seq`` is assigned per
``(venue, trading_pair, kind)`` stream, so it is NOT comparable across kinds and events must
never be re-sorted across kinds by ``seq``; it is carried only for diagnostics.

Gap resync: per ``(venue, trading_pair)`` the book is INVALID from the start until the first
snapshot. A gap on a book stream (``book_delta`` or ``book_snapshot``) invalidates it again.
A valid book that is invalidated also gets an empty ORDER_BOOK_SNAPSHOT event
(``data["reset_reason"] == "gap"``) so no stale depth stays visible or fillable until the next
snapshot. Deltas are dropped while the book is invalid; a snapshot re-validates it.
Trade-stream gaps are counted but never invalidate the book, and trades always pass.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from data_type_primitives.tape import (
    BookDeltaRecord,
    BookSnapshotRecord,
    QuoteRecord,
    TapeGap,
    TradeRecord,
    merge_tapes,
    ns_to_seconds,
)

from market_simulator.replay.data_types import ReplayEvent, ReplayEventType

_BOOK_KINDS = ("book_delta", "book_snapshot")


@dataclass
class TapeReplayStats:
    """Counters describing what the adapter emitted, dropped and detected."""

    gaps: list[TapeGap] = field(default_factory=list)
    gaps_by_gap_kind: Counter[str] = field(default_factory=Counter)
    gaps_by_record_kind: Counter[str] = field(default_factory=Counter)
    snapshots: int = 0
    deltas: int = 0
    trades: int = 0
    quotes_skipped: int = 0
    deltas_dropped: int = 0
    deltas_dropped_before_first_snapshot: int = 0
    book_resets: int = 0

    @property
    def gaps_total(self) -> int:
        return len(self.gaps)


def _levels(levels: tuple) -> list[tuple[Decimal, Decimal]]:
    return [(entry.price, entry.quantity) for entry in levels]


@dataclass
class TapeAdapterState:
    """Per-(venue, pair) book validity, persistable across ``iter_tape_events`` calls."""

    valid_books: set[tuple[str, str]] = field(default_factory=set)
    seen_snapshot: set[tuple[str, str]] = field(default_factory=set)


def _common(record: BookSnapshotRecord | BookDeltaRecord | TradeRecord, eff_ns: int) -> dict:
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
    record: BookSnapshotRecord | BookDeltaRecord | TradeRecord,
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


def _book_reset_event(gap: TapeGap, eff_ns: int) -> ReplayEvent:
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


def iter_tape_events(
    *paths: str | Path,
    stats: TapeReplayStats | None = None,
    state: TapeAdapterState | None = None,
) -> Iterator[ReplayEvent]:
    """Yield ReplayEvents from one or more tapes, merged by ``recv_ts_ns``.

    ``stats`` (if given) is updated as the iterator is consumed. ``state`` carries book
    validity across calls (continuation files); sequence gaps are still only detected
    among the files passed to a single call.

    Event time (``ts_ns`` / ``timestamp``) is the effective merge time: the running max of
    ``recv_ts_ns`` over the merged stream, so a late record is never replayed before
    records that were already yielded. The raw time stays in ``data["recv_ts_ns"]``.
    """
    stats = stats if stats is not None else TapeReplayStats()
    state = state if state is not None else TapeAdapterState()
    valid_books = state.valid_books
    seen_snapshot = state.seen_snapshot
    eff_ns = 0

    for item in merge_tapes(*paths, emit_gaps=True):
        if isinstance(item, TapeGap):
            stats.gaps.append(item)
            stats.gaps_by_gap_kind[item.gap_kind] += 1
            stats.gaps_by_record_kind[item.record_kind] += 1
            gap_key = (item.venue, item.trading_pair)
            if item.record_kind in _BOOK_KINDS and gap_key in valid_books:
                valid_books.discard(gap_key)
                stats.book_resets += 1
                yield _book_reset_event(item, max(eff_ns, item.recv_ts_ns))
            continue

        eff_ns = max(eff_ns, item.recv_ts_ns)
        key = (item.venue, item.trading_pair)
        if isinstance(item, BookSnapshotRecord):
            valid_books.add(key)
            seen_snapshot.add(key)
            stats.snapshots += 1
            data = _common(item, eff_ns)
            data["bids"] = _levels(item.bids)
            data["asks"] = _levels(item.asks)
            yield _event(item, ReplayEventType.ORDER_BOOK_SNAPSHOT, data, eff_ns)
        elif isinstance(item, BookDeltaRecord):
            if key not in valid_books:
                stats.deltas_dropped += 1
                if key not in seen_snapshot:
                    stats.deltas_dropped_before_first_snapshot += 1
                continue
            stats.deltas += 1
            data = _common(item, eff_ns)
            data["bid_diffs"] = _levels(item.bids)
            data["ask_diffs"] = _levels(item.asks)
            yield _event(item, ReplayEventType.ORDER_BOOK_DIFF, data, eff_ns)
        elif isinstance(item, TradeRecord):
            stats.trades += 1
            data = _common(item, eff_ns)
            data["price"] = item.price
            data["amount"] = item.size
            data["is_buyer_maker"] = item.side.name == "SELL"
            data["trade_id"] = item.trade_id
            data["book_authoritative"] = True
            yield _event(item, ReplayEventType.TRADE, data, eff_ns)
        elif isinstance(item, QuoteRecord):
            stats.quotes_skipped += 1
