"""SandboxEngine: orchestrates a complete offline simulation.

Wires together:
  - SimulatedConnectorCore (L0 simulated venue)
  - ReplayDataSource (historical data feed)
  - SimulatedClock (deterministic time)

And drives a simulation loop that can run real controllers + executors
against replayed market data.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import numpy as np

from market_simulator.connector.core import SimulatedConnectorCore
from market_simulator.core.clock import SimulatedClock
from market_simulator.replay.data_types import ReplayEvent, event_time_ns
from market_simulator.replay.replay_source import ReplayDataSource, apply_replay_event
from market_simulator.replay.tape_adapter import TapeReplayStats
from market_simulator.simulator.exchange import SimulatedExchangeConfig
from market_simulator.simulator.fee_model import FeeModel, FlatFeeModel
from market_simulator.simulator.matching_engine import LimitOrderEngine, MatchingEngine

logger = logging.getLogger(__name__)


def _tag_events(
    idx: int, events: Iterable[ReplayEvent]
) -> Iterator[tuple[int, float, int, int, ReplayEvent]]:
    """Tag events with the merge key (ns, raw float ts, stream index, position in stream)."""
    for pos, event in enumerate(events):
        yield event_time_ns(event), event.timestamp, idx, pos, event


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class SandboxConfig:
    """Configuration for a sandbox simulation run."""

    # Time range
    start_timestamp: float = 0.0
    end_timestamp: float = 0.0
    tick_interval: float = 1.0  # seconds between ticks

    # Exchange configs (one per simulated exchange)
    exchanges: list[SimulatedExchangeConfig] = field(default_factory=list)

    # Matching and fee models (shared defaults, can override per exchange)
    matching_engine: MatchingEngine | None = None
    fee_model: FeeModel | None = None


# ---------------------------------------------------------------------------
# Simulation results
# ---------------------------------------------------------------------------


@dataclass
class SimulationResult:
    """Results from a sandbox simulation run."""

    start_time: float
    end_time: float
    ticks_processed: int
    events_replayed: int
    final_balances: dict[str, dict[str, Decimal]]  # exchange_name -> {currency: balance}
    orders_placed: int
    orders_filled: int
    orders_cancelled: int

    # Performance metrics
    max_drawdown: Decimal = Decimal("0")
    max_drawdown_pct: float = 0.0
    sharpe_ratio: float = 0.0
    profit_factor: float = 0.0
    total_pnl: Decimal = Decimal("0")
    win_rate: float = 0.0
    total_trades: int = 0


# ---------------------------------------------------------------------------
# SandboxEngine
# ---------------------------------------------------------------------------


class SandboxEngine:
    """Orchestrates an offline simulation.

    Usage:
        config = SandboxConfig(
            start_timestamp=1000.0,
            end_timestamp=2000.0,
            tick_interval=1.0,
            exchanges=[SimulatedExchangeConfig(
                name="sim_binance",
                trading_pairs=["BTC-USDT"],
                initial_balances={"USDT": Decimal("10000"), "BTC": Decimal("1")},
            )],
        )

        engine = SandboxEngine(config)
        engine.add_replay_data("sim_binance", replay_source)

        # Option 1: Run with a tick callback (no hummingbot strategy)
        result = engine.run(on_tick=my_callback)

        # Option 2: Get connectors dict for injecting into StrategyV2Base
        connectors = engine.connectors
    """

    def __init__(self, config: SandboxConfig) -> None:
        self._config = config
        # An explicitly configured window is never overwritten by data-derived inference.
        self._explicit_window = not (config.start_timestamp == 0 and config.end_timestamp == 0)
        self._clock = SimulatedClock(
            start_time=config.start_timestamp,
            tick_size=config.tick_interval,
        )

        # Create connectors
        self._connectors: dict[str, SimulatedConnectorCore] = {}
        self._replay_sources: dict[str, ReplayDataSource] = {}

        for ex_config in config.exchanges:
            connector = SimulatedConnectorCore(
                config=ex_config,
                matching_engine=config.matching_engine or LimitOrderEngine(),
                fee_model=config.fee_model or FlatFeeModel(),
            )
            self._connectors[ex_config.name] = connector

        # Track replay position per exchange to avoid re-applying events
        self._replay_cursors: dict[str, float] = {}

        # Stats
        self._events_replayed = 0

    # -------------------------------------------------------------------
    # Properties
    # -------------------------------------------------------------------

    @property
    def clock(self) -> SimulatedClock:
        return self._clock

    @property
    def connectors(self) -> dict[str, SimulatedConnectorCore]:
        """Get the connector cores by exchange name (wrap them in the parent's adapter)."""
        return dict(self._connectors)

    def get_connector(self, name: str) -> SimulatedConnectorCore:
        return self._connectors[name]

    # -------------------------------------------------------------------
    # Data setup
    # -------------------------------------------------------------------

    def add_replay_data(self, exchange_name: str, source: ReplayDataSource) -> None:
        """Add replay data for a specific exchange."""
        if exchange_name not in self._connectors:
            raise ValueError(f"Unknown exchange: {exchange_name}")
        self._replay_sources[exchange_name] = source
        self._refresh_inferred_window()

    def add_tape(self, exchange_name: str, *paths: str | Path) -> TapeReplayStats:
        """Add hb-tape file(s) for an exchange (merged by recv_ts_ns); returns gap stats.

        Like add_replay_data, infers the start/end time (and clock) as the union over all
        added data when the config does not specify a time range.
        """
        if exchange_name not in self._connectors:
            raise ValueError(f"Unknown exchange: {exchange_name}")
        source = self._replay_sources.setdefault(exchange_name, ReplayDataSource())
        stats = source.add_tape(*paths)
        self._refresh_inferred_window()
        return stats

    def _refresh_inferred_window(self) -> None:
        """Recompute start/end/clock as the union over all sources (explicit config wins)."""
        if self._explicit_window:
            return
        ranges = [r for r in (s.time_range for s in self._replay_sources.values()) if r]
        if not ranges:
            return
        self._config.start_timestamp = min(r[0] for r in ranges)
        self._config.end_timestamp = max(r[1] for r in ranges)
        # Seed the clock with the exact first-event ns (float seconds would round it).
        first_ns = min(
            event_time_ns(next(s.events())) for s in self._replay_sources.values() if s.time_range
        )
        self._clock.reset(start_ns=first_ns)

    # -------------------------------------------------------------------
    # Initialization
    # -------------------------------------------------------------------

    def initialize(self) -> None:
        """Initialize all connectors: sync balances, trading rules, set ready."""
        self._prepare_connectors()
        # Apply initial replay events (order book snapshots at start)
        self._apply_events_up_to(self._config.start_timestamp)

    def _prepare_connectors(self) -> None:
        """Sync balances and trading rules and mark every connector ready."""
        loop = asyncio.new_event_loop()
        try:
            for connector in self._connectors.values():
                loop.run_until_complete(connector.update_balances())
                loop.run_until_complete(connector.update_trading_rules())
                connector.sim_exchange.ready = True
        finally:
            loop.close()

    # -------------------------------------------------------------------
    # Simulation loop
    # -------------------------------------------------------------------

    def run(
        self,
        on_tick: Callable[[float, dict[str, SimulatedConnectorCore]], None] | None = None,
    ) -> SimulationResult:
        """Run the simulation from start to end.

        Args:
            on_tick: Optional callback called each tick with (timestamp, connectors).
                     Use this to implement custom strategy logic without needing
                     StrategyV2Base.

        Returns:
            SimulationResult with final state.
        """
        try:
            return self._run(on_tick)
        finally:
            self._end_record_management()

    def _end_record_management(self) -> None:
        """Hand epoch handling back to the exchanges (standalone ticks work again)."""
        for connector in self._connectors.values():
            connector.sim_exchange._end_record_management()  # noqa: SLF001

    def _run(
        self,
        on_tick: Callable[[float, dict[str, SimulatedConnectorCore]], None] | None,
    ) -> SimulationResult:
        # Mark every exchange engine-driven up front (also when a step applies no record).
        for connector in self._connectors.values():
            connector.sim_exchange._begin_record()  # noqa: SLF001
        self.initialize()

        start = self._config.start_timestamp
        end = self._config.end_timestamp
        tick_interval = self._config.tick_interval

        ticks = 0
        timestamp = start

        while timestamp <= end:
            # 1. Apply replay events up to this timestamp. The record epoch advances only
            # when a record is actually applied (inside _apply_events_up_to): a step with no
            # new record gives no new market data, so orders already filled stay skipped.
            self._apply_events_up_to(timestamp)

            # 2. Call user tick callback (place/cancel orders)
            if on_tick:
                on_tick(timestamp, self._connectors)

            # 3. Tick all connectors (processes order matching AFTER user actions)
            for connector in self._connectors.values():
                connector.sim_exchange.process_tick(timestamp)

            ticks += 1
            timestamp += tick_interval

        # Collect results
        return self._build_result(start, end, ticks)

    def run_events(
        self,
        on_event: Callable[[ReplayEvent, dict[str, SimulatedConnectorCore]], None] | None = None,
    ) -> SimulationResult:
        """Run the simulation event by event (one step per replay record, no tick grid).

        For each record i, in source order (``recv_ts_ns`` then line order):
          1. the clock is set to the record's ns time;
          2. the record is applied (book snapshot/diff, or trade routed to
             ``sim_exchange.process_trade`` with ``event.timestamp``);
          3. every connector's ``process_tick(event.timestamp)`` runs;
          4. ``on_event(event, connectors)`` is called once.

        No-look-ahead rule: orders placed in callback i are first visible to record i+1 or
        later, which is strictly later in (recv_ts_ns, line order), so an order can never
        fill from the record that was visible when it was placed. Records with equal
        ``recv_ts_ns`` each get their own callback and follow the same rule.

        Order types: LIMIT orders follow the strictly-later rule above. A MARKET order is
        matched once, synchronously at placement, against the book as of record i (a
        zero-latency taker using only data already seen): a synchronous matching attempt at
        placement whose price/quantity depend on the configured matching engine (e.g. VWAP
        across levels with OrderBookDepthEngine); any open remainder (empty or insufficient
        book) is retried on later records only: a record can fill a given order at most once
        (a MARKET order that matched at placement or on its spawning tick, e.g. the child of a
        fired stop, is not matched again by the same record's tick; its remainder waits for
        the next record).

        Records with event time below ``start_timestamp`` are not stepped. First ALL
        sources are warmed up (every pre-window record, in global order): snapshots, diffs,
        resets AND trades are applied to the book state (trades consume depth in float-only
        replay), with no exchange matching, ticks or callbacks. Then the in-window records
        are stepped. Iteration stops after ``end_timestamp`` (no error is raised).

        ``ticks_processed`` in the result is the number of records stepped.
        """
        try:
            return self._run_events(on_event)
        finally:
            self._end_record_management()

    def _run_events(
        self,
        on_event: Callable[[ReplayEvent, dict[str, SimulatedConnectorCore]], None] | None,
    ) -> SimulationResult:
        self._prepare_connectors()
        start = self._config.start_timestamp
        end = self._config.end_timestamp
        # Like run(): only records inside [start_timestamp, end_timestamp] are stepped; earlier
        # ones are warmed up (book state only) and later ones end the run. The clock is seeded
        # from the first in-window record (reset directly to its exact ns).
        self._clock.reset()
        connectors = [self._connectors[name] for name in self._replay_sources]
        merged = heapq.merge(
            *(
                _tag_events(idx, source.events(end_time=end))
                for idx, source in enumerate(self._replay_sources.values())
            ),
            key=lambda t: t[:4],
        )

        def books_of(idx: int) -> dict:
            connector = connectors[idx]
            return {
                pair: connector.sim_exchange.get_order_book(pair)
                for pair in connector.trading_pairs
            }

        # Phase 1: warm up ALL sources (global order) before stepping any in-window event.
        # Pre-window trades update book state too (consuming depth in float-only replay) but
        # trigger no exchange matching, ticks or callbacks. The merged iterator is drained
        # lazily (no buffering); the first in-window record ends the phase.
        merged_iter = iter(merged)
        pending: list[tuple[int, float, int, int, ReplayEvent]] = []
        for item in merged_iter:
            if item[4].timestamp >= start:
                pending.append(item)
                break
            apply_replay_event(item[4], books_of(item[2]))

        # Phase 2: step the in-window events (streamed in global order).
        count = 0
        for ns, _, idx, _, event in itertools.chain(pending, merged_iter):
            connector = connectors[idx]
            order_books = books_of(idx)
            if count == 0:
                self._clock.reset(start_ns=ns)  # exact first ns, even if negative
            else:
                self._clock.set_time_ns(ns)
            for conn in self._connectors.values():
                conn.sim_exchange._begin_record()  # noqa: SLF001
            apply_replay_event(event, order_books, on_trade=connector.sim_exchange.process_trade)
            self._events_replayed += 1
            for conn in self._connectors.values():
                conn.sim_exchange.process_tick(event.timestamp)
            if on_event:
                on_event(event, self._connectors)
            count += 1

        return self._build_result(start, end, count)

    # -------------------------------------------------------------------
    # Internal
    # -------------------------------------------------------------------

    def _apply_events_up_to(self, timestamp: float) -> None:
        """Apply replay events from last cursor position up to timestamp."""
        for exchange_name, source in self._replay_sources.items():
            connector = self._connectors[exchange_name]
            order_books = {
                pair: connector.sim_exchange.get_order_book(pair)
                for pair in connector.trading_pairs
            }

            cursor = self._replay_cursors.get(exchange_name, float("-inf"))

            for event in source.events(end_time=timestamp):
                if event.timestamp <= cursor:
                    continue
                if event.timestamp > timestamp:
                    break
                # Each applied record is its own epoch, so a trade fill from an earlier
                # record of the batch does not suppress tick matching against a later one.
                connector.sim_exchange._begin_record()  # noqa: SLF001
                apply_replay_event(
                    event, order_books, on_trade=connector.sim_exchange.process_trade
                )
                self._events_replayed += 1

            self._replay_cursors[exchange_name] = timestamp

    def _build_result(self, start: float, end: float, ticks: int) -> SimulationResult:
        """Collect final simulation state and compute performance metrics."""
        from market_simulator.core.types import OrderStatus, TradeType
        from market_simulator.metrics.performance import calculate_all_metrics

        final_balances: dict[str, dict[str, Decimal]] = {}
        total_orders = 0
        total_filled = 0
        total_cancelled = 0
        filled_orders: list[tuple[float, float]] = []  # (timestamp, quote_pnl)

        for name, connector in self._connectors.items():
            final_balances[name] = connector.sim_exchange.balance_manager.get_all_balances()

            tracker = connector.sim_exchange.order_tracker
            for order in tracker.all_orders.values():
                total_orders += 1
                if order.status == OrderStatus.FILLED:
                    total_filled += 1
                    # Quote-currency flow: SELL = +revenue, BUY = -cost
                    # Exact settled quote (what balances moved by), not rounded VWAP x qty.
                    notional = float(order.filled_quote)
                    fee = float(order.fee_paid)
                    if order.trade_type == TradeType.SELL:
                        quote_flow = notional - fee
                    else:
                        quote_flow = -notional - fee
                    filled_orders.append((order.last_update_timestamp, quote_flow))
                elif order.status == OrderStatus.CANCELLED:
                    total_cancelled += 1

        # Compute performance metrics from chronological trade flows
        max_drawdown = Decimal("0")
        max_drawdown_pct = 0.0
        sharpe_ratio = 0.0
        profit_factor = 0.0
        total_pnl = Decimal("0")
        win_rate = 0.0
        total_trades = total_filled

        if filled_orders:
            # Sort by timestamp for cumulative P&L series
            filled_orders.sort(key=lambda t: t[0])
            flows = [f for _, f in filled_orders]

            # Build cumulative P&L series
            cumulative = np.cumsum(np.array(flows, dtype=np.float64))

            total_pnl = Decimal(str(cumulative[-1]))

            if len(cumulative) >= 2:
                dd, dd_pct, sharpe_ratio, profit_factor = calculate_all_metrics(
                    cumulative, len(cumulative)
                )
                max_drawdown = Decimal(str(dd))
                max_drawdown_pct = dd_pct

            wins = sum(1 for f in flows if f > 0.0)
            win_rate = wins / len(flows) if flows else 0.0

        return SimulationResult(
            start_time=start,
            end_time=end,
            ticks_processed=ticks,
            events_replayed=self._events_replayed,
            final_balances=final_balances,
            orders_placed=total_orders,
            orders_filled=total_filled,
            orders_cancelled=total_cancelled,
            max_drawdown=max_drawdown,
            max_drawdown_pct=max_drawdown_pct,
            sharpe_ratio=sharpe_ratio,
            profit_factor=profit_factor,
            total_pnl=total_pnl,
            win_rate=win_rate,
            total_trades=total_trades,
        )
