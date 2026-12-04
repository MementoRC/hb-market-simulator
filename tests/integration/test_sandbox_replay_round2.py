"""Round-2 review regressions for run_events warm-up, market orders and the clock (#86)."""

from __future__ import annotations

from decimal import Decimal

from market_simulator.core.types import OrderStatus, TradeType
from market_simulator.core.types import OrderType as SimOrderType
from market_simulator.hb_compat.sandbox_engine import SandboxConfig, SandboxEngine
from market_simulator.replay.replay_source import ReplayDataSource
from market_simulator.simulator.exchange import SimulatedExchangeConfig

D = Decimal
PAIR = "BTC-USDT"


def _snap(ts: float, bids, asks, pair: str = PAIR) -> dict:
    return {
        "timestamp": ts,
        "trading_pair": pair,
        "bids": [(D(p), D(q)) for p, q in bids],
        "asks": [(D(p), D(q)) for p, q in asks],
    }


def _exchange(name: str) -> SimulatedExchangeConfig:
    return SimulatedExchangeConfig(
        name=name,
        trading_pairs=[PAIR],
        initial_balances={"USDT": D("100000"), "BTC": D("2")},
    )


def _engine(sources: dict[str, ReplayDataSource], window: tuple[float, float] = (0.0, 0.0)):
    config = SandboxConfig(
        start_timestamp=window[0],
        end_timestamp=window[1],
        exchanges=[_exchange(name) for name in sources],
    )
    engine = SandboxEngine(config)
    for name, source in sources.items():
        engine.add_replay_data(name, source)
    return engine


class TestWarmUpAppliesTrades:
    def test_pre_window_trade_consumes_depth_in_float_only_replay(self):
        source = ReplayDataSource()
        source.add_order_book_snapshots([_snap(1000.0, [(100, 1)], [(101, 1)])])
        # Sell aggressor at 100 removes the whole bid level before the window opens.
        source.add_trades(
            [
                {
                    "timestamp": 1001.0,
                    "trading_pair": PAIR,
                    "price": 100,
                    "amount": 1,
                    "is_buyer_maker": True,
                },
                {
                    "timestamp": 1003.0,
                    "trading_pair": PAIR,
                    "price": 101,
                    "amount": D("0.25"),
                    "is_buyer_maker": False,
                },
            ]
        )
        engine = _engine({"sim_ex": source}, (1002.0, 1010.0))
        depth: list = []
        fills: list[int] = []

        def on_event(event, connectors) -> None:
            book = connectors["sim_ex"].sim_exchange.get_order_book(PAIR)
            depth.append((book.get_depth(TradeType.BUY, 10), book.get_depth(TradeType.SELL, 10)))
            fills.append(len(connectors["sim_ex"].sim_exchange.order_tracker.all_orders))

        result = engine.run_events(on_event)

        assert result.ticks_processed == 1
        assert depth[0] == ([], [(D(101), D("0.75"))])
        assert fills == [0]  # warm-up trades never reach exchange matching


class TestTwoPhaseWarmUp:
    def test_other_exchange_pre_window_event_is_applied_before_in_window_callback(self):
        # Both events round to the same ns; the pre-window one belongs to the later source.
        start = 1000.0000000003
        a = ReplayDataSource()
        a.add_order_book_snapshots([_snap(1000.0000000004, [(100, 1)], [(101, 1)])])
        b = ReplayDataSource()
        b.add_order_book_snapshots([_snap(1000.0000000001, [(200, 1)], [(201, 1)])])
        engine = _engine({"sim_a": a, "sim_b": b}, (start, 1001.0))
        seen_b_bid: list = []

        def on_event(event, connectors) -> None:
            book_b = connectors["sim_b"].sim_exchange.get_order_book(PAIR)
            seen_b_bid.append(book_b.best_bid)

        result = engine.run_events(on_event)

        assert result.ticks_processed == 1
        assert seen_b_bid == [D(200)]


class TestMarketOrderOnEmptyBook:
    def test_unfilled_market_order_stays_open_and_fills_on_later_snapshot(self):
        source = ReplayDataSource()
        source.add_order_book_snapshots(
            [
                _snap(1000.0, [(100, 5)], []),  # no asks: nothing to buy
                _snap(1001.0, [(100, 5)], [(101, 5)]),
            ]
        )
        engine = _engine({"sim_ex": source})
        state: list[tuple[OrderStatus, Decimal]] = []
        placed: list[str] = []

        def on_event(event, connectors) -> None:
            ex = connectors["sim_ex"].sim_exchange
            if not placed:
                placed.append(ex.buy(PAIR, D("0.1"), SimOrderType.MARKET, D("0")))
            order = ex.get_in_flight_order(placed[0])
            state.append((order.status, order.filled_amount))

        engine.run_events(on_event)

        assert state[0] == (OrderStatus.OPEN, D("0"))  # empty book: not filled, not cancelled
        assert state[1] == (OrderStatus.FILLED, D("0.1"))  # retried by the next record's tick
        order = engine.get_connector("sim_ex").sim_exchange.get_in_flight_order(placed[0])
        assert order.filled_price == D(101)


class TestNegativeStart:
    def test_negative_inferred_start_does_not_raise_and_seeds_exact_clock(self):
        source = ReplayDataSource()
        source.add_order_book_snapshots(
            [_snap(-5.0, [(100, 1)], [(101, 1)]), _snap(-4.0, [(100, 2)], [(101, 2)])]
        )
        engine = _engine({"sim_ex": source})
        clock_ns: list[int] = []

        engine.run_events(lambda e, c: clock_ns.append(engine.clock.time_ns()))

        assert clock_ns == [-5_000_000_000, -4_000_000_000]
