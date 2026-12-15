"""ReplayDataSource: feeds time-ordered market data to SimulatedExchange.

Given loaded historical data (trades, candles, order book snapshots),
produces a stream of events ordered by timestamp. The SandboxEngine
consumes these events to drive the simulation.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path

from market_simulator.core.types import TradeType
from market_simulator.replay.data_types import (
    ReplayEvent,
    ReplayEventType,
    event_time_ns,
)
from market_simulator.replay.tape_adapter import (
    LoadedTape,
    TapeReplayStats,
    load_tape,
    replay_events,
)
from market_simulator.simulator.order_book import SimulatedOrderBook


class ReplayDataSource:
    """Merges multiple data streams into a single time-ordered event stream.

    Usage:
        source = ReplayDataSource()
        source.add_trades(trades_list)
        source.add_candles(candles_list, generate_order_book=True)
        source.add_order_book_snapshots(snapshots_list)

        for event in source.events(start_time=t0, end_time=t1):
            apply_event_to_exchange(event)
    """

    def __init__(self) -> None:
        self._events: list[ReplayEvent] = []
        self._sorted = False
        self._tapes: list[LoadedTape] = []
        self._tape_book_pairs: set[str] = set()
        self._plain_book_pairs: set[str] = set()
        self._tape_pairs: set[str] = set()
        self._plain_trade_pairs: set[str] = set()

    def add_trades(self, trades: list[dict]) -> None:
        """Add trade records to the replay stream.

        Each dict must have: timestamp, trading_pair, price, amount, is_buyer_maker
        Optional: trade_id

        Raises ``ValueError`` for a trading pair that has tape data (tape trades are the
        authoritative trade source for that pair).
        """
        pairs = {t["trading_pair"] for t in trades}
        self._check_no_trade_mix(pairs & self._tape_pairs)
        self._plain_trade_pairs |= pairs
        for t in trades:
            self._events.append(
                ReplayEvent(
                    timestamp=t["timestamp"],
                    event_type=ReplayEventType.TRADE,
                    trading_pair=t["trading_pair"],
                    data=t,
                )
            )
        self._sorted = False

    def add_candles(
        self,
        candles: list[dict],
        generate_order_book: bool = True,
        spread_bps: Decimal = Decimal("10"),
        depth_levels: int = 5,
        depth_quantity: Decimal = Decimal("1.0"),
    ) -> None:
        """Add candle records to the replay stream.

        If generate_order_book=True, synthetic order book snapshots are
        generated from each candle's close price with the given spread and depth.
        """
        if generate_order_book:
            self._register_plain_book_pairs({c["trading_pair"] for c in candles})
        for c in candles:
            self._events.append(
                ReplayEvent(
                    timestamp=c["timestamp"],
                    event_type=ReplayEventType.CANDLE,
                    trading_pair=c["trading_pair"],
                    data=c,
                )
            )

            if generate_order_book:
                close = Decimal(str(c["close"]))
                half_spread = close * spread_bps / Decimal("20000")
                mid = close
                bids = []
                asks = []
                for i in range(depth_levels):
                    offset = half_spread * (i + 1)
                    bids.append((mid - offset, depth_quantity))
                    asks.append((mid + offset, depth_quantity))

                self._events.append(
                    ReplayEvent(
                        timestamp=c["timestamp"],
                        event_type=ReplayEventType.ORDER_BOOK_SNAPSHOT,
                        trading_pair=c["trading_pair"],
                        data={
                            "timestamp": c["timestamp"],
                            "trading_pair": c["trading_pair"],
                            "bids": bids,
                            "asks": asks,
                        },
                    )
                )
        self._sorted = False

    def add_order_book_snapshots(self, snapshots: list[dict]) -> None:
        """Add order book snapshots to the replay stream.

        Each dict must have: timestamp, trading_pair, bids, asks
        """
        self._register_plain_book_pairs({s["trading_pair"] for s in snapshots})
        for s in snapshots:
            self._events.append(
                ReplayEvent(
                    timestamp=s["timestamp"],
                    event_type=ReplayEventType.ORDER_BOOK_SNAPSHOT,
                    trading_pair=s["trading_pair"],
                    data=s,
                )
            )
        self._sorted = False

    def add_order_book_diffs(self, diffs: list[dict]) -> None:
        """Add incremental order book updates to the replay stream.

        Each dict must have: timestamp, trading_pair, bid_diffs, ask_diffs as
        lists of (price, absolute quantity); quantity 0 removes the level.
        """
        self._register_plain_book_pairs({d["trading_pair"] for d in diffs})
        for d in diffs:
            self._events.append(
                ReplayEvent(
                    timestamp=d["timestamp"],
                    event_type=ReplayEventType.ORDER_BOOK_DIFF,
                    trading_pair=d["trading_pair"],
                    data=d,
                )
            )
        self._sorted = False

    def add_tape(self, *paths: str | Path) -> TapeReplayStats:
        """Register hb-tape files (merged by effective recv time) with the replay stream.

        Each file is read exactly once, when added (its mapped records and gap markers are
        cached; the path is never re-opened). Gap detection is per recording file, with its own
        running-max effective time. The cached files are merged by effective ts (ties: file
        registration order, then position in file), and book validity (invalid until a
        snapshot or quote; reset on a book-stream gap; deltas dropped while invalid) is applied
        over the merged stream per ``(venue, pair)``. A file that begins with deltas continues
        the current book state.

        Cross-file continuity for legacy/mixed pairs follows header ``created_ts_ns`` order
        (ties: registration order). Session-mode continuity is instead checked in merge order
        per ``(venue, pair, kind)`` stream within a session: a seq that is not previous + 1
        after the file changes is a ``seq_cross_file`` gap; a same-file transition is also
        checked in merge order and reported as ``seq``. ``venue_seq`` is likewise checked in
        merge order per ``(venue, pair, epoch)`` (the reader's rule: snapshots re-baseline, a
        missing ``venue_seq`` clears the baseline). ``out_of_order`` stays the reader's
        per-file check. For legacy/mixed pairs, for each
        ``(venue, pair, kind)`` stream the next file's first seq is
        compared with the previous file's last seq: ``prev + 1`` is continuous (no event).
        Session rules (one recorder session per pair at a time), decided per pair over ALL
        tapes registered so far, before any event is produced: if every file containing the
        pair has a header ``extra["session_id"]`` (blank/whitespace ids are legacy), each id
        is one session; a later session's first record is a break
        (``stats.session_breaks``), while the same id is never a break (a seq discontinuity,
        even a restart at 1, is a gap). Sessions of a pair whose time ranges overlap
        (ties included) raise ``ValueError`` (concurrent recorders are unsupported); the
        source is left unchanged. Legacy pairs, and pairs mixing legacy and id files, ignore
        ids and use the seq heuristic: a first seq of 1 that does not continue the stream is
        a restart (for a pair's first record in a file, any prior history of the pair
        qualifies). Anything else, including 0, is a cross-file gap
        (``gap_kind == "seq_cross_file"``, counted in ``stats.gaps``). A break resets the
        pair's book before the triggering record and starts a new session epoch. A gap
        resets the book on book streams only.

        The returned stats are cumulative over all registered files and are a fresh object
        each call (earlier ones are stale).

        A trading pair that has tape book data cannot also have non-tape snapshots/diffs
        (in either order of adding): ``ValueError``. Likewise non-tape (CSV) trades cannot
        share a trading pair with any tape data: ``ValueError``.
        """
        tapes = [*self._tapes, *(load_tape(p) for p in paths)]
        stats = TapeReplayStats()
        tape_events = list(replay_events(tapes, stats))
        # Pairs come from every record in the tapes, not just materialised events: a delta-only
        # pair whose deltas are all dropped still has tape data.
        tape_book_pairs = {p for t in tapes for p in t.book_pairs}
        self._check_no_mix(tape_book_pairs & self._plain_book_pairs)
        tape_pairs = {p for t in tapes for p in t.pairs}
        self._check_no_trade_mix(tape_pairs & self._plain_trade_pairs)
        self._tape_pairs = tape_pairs
        self._events = [e for e in self._events if e.ts_ns is None]
        self._events.extend(tape_events)
        self._tapes = tapes
        self._tape_book_pairs = tape_book_pairs
        self._sorted = False
        return stats

    @staticmethod
    def _check_no_mix(pairs: set[str]) -> None:
        if pairs:
            raise ValueError(
                f"Mixing tape book data and non-tape snapshots/diffs for the same trading "
                f"pair is unsupported: {sorted(pairs)}; "
                f"use separate ReplayDataSource instances per segment"
            )

    @staticmethod
    def _check_no_trade_mix(pairs: set[str]) -> None:
        if pairs:
            raise ValueError(
                f"Mixing tape data and non-tape (CSV) trades for the same trading "
                f"pair is unsupported: {sorted(pairs)}; "
                f"use separate ReplayDataSource instances per segment"
            )

    def _register_plain_book_pairs(self, pairs: set[str]) -> None:
        self._check_no_mix(pairs & self._tape_book_pairs)
        self._plain_book_pairs |= pairs

    @staticmethod
    def _sort_key(e: ReplayEvent) -> tuple[int, int, float, int]:
        """(event_ns, is_float_only, raw timestamp, type rank).

        Tape events (``ts_ns`` set) sort first at an ns and keep their exact merge order
        (insertion order; the effective merge time is already monotonic). Float-only events
        order by raw float timestamp inside one rounded ns; event type only breaks exact ties.
        """
        if e.ts_ns is not None:
            return (e.ts_ns, 0, 0.0, 0)
        return (event_time_ns(e), 1, e.timestamp, e.event_type.value)

    def _sort(self) -> None:
        """Stable sort by ``_sort_key``; remaining ties keep insertion order."""
        if self._sorted:
            return
        self._events.sort(key=self._sort_key)
        self._sorted = True

    def events(
        self,
        start_time: float | None = None,
        end_time: float | None = None,
    ) -> Iterator[ReplayEvent]:
        """Yield events in timestamp order within the given time range."""
        self._sort()

        for event in self._events:
            if start_time is not None and event.timestamp < start_time:
                continue
            if end_time is not None and event.timestamp > end_time:
                break
            yield event

    @property
    def time_range(self) -> tuple[float, float] | None:
        """Return (earliest, latest) timestamps, or None if empty."""
        if not self._events:
            return None
        self._sort()
        return self._events[0].timestamp, self._events[-1].timestamp

    @property
    def event_count(self) -> int:
        return len(self._events)


def apply_replay_event(
    event: ReplayEvent,
    order_books: dict[str, SimulatedOrderBook],
    on_trade: Callable[[str, Decimal, Decimal, TradeType | None, float], None] | None = None,
) -> None:
    """Apply a replay event to the appropriate order book.

    This is the standard event handler used by the simulation loop. For TRADE
    events, ``on_trade(pair, price, amount, aggressor_side, event_timestamp)`` is
    invoked after the book is updated (pass ``exchange.process_trade`` for
    trade-through fills). ``aggressor_side`` is None when the tape does not say.
    """
    pair = event.trading_pair
    book = order_books.get(pair)
    if book is None:
        return

    if event.event_type == ReplayEventType.ORDER_BOOK_SNAPSHOT:
        book.apply_snapshot(
            bids=event.data["bids"],
            asks=event.data["asks"],
        )
    elif event.event_type == ReplayEventType.ORDER_BOOK_DIFF:
        book.apply_diffs(
            bid_diffs=event.data.get("bid_diffs", []),
            ask_diffs=event.data.get("ask_diffs", []),
        )
    elif event.event_type == ReplayEventType.TRADE:
        price = Decimal(str(event.data["price"]))
        amount = Decimal(str(event.data["amount"]))
        # is_buyer_maker=True means sell aggressor
        side = TradeType.SELL if event.data.get("is_buyer_maker", False) else TradeType.BUY
        if event.data.get("book_authoritative"):
            # Tape deltas carry absolute sizes: the book already reflects this trade.
            book.record_trade_price(price)
        else:
            book.apply_trade(price, amount, side)
        if on_trade is not None:
            # Missing aggressor info is reported as None (engine skips it).
            known = event.data.get("is_buyer_maker") is not None
            on_trade(pair, price, amount, side if known else None, event.timestamp)
