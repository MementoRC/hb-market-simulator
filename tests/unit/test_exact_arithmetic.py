"""Operand-sized exact arithmetic: float-derived depth must fill exactly and never abort."""

from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction

import pytest

from market_simulator.core.exact import (
    MAX_EXACT_DIGITS,
    STATS,
    exact_add,
    exact_eval,
    exact_mul,
    exact_sub,
)
from market_simulator.core.types import InFlightOrder, OrderStatus, OrderType, TradeType
from market_simulator.hb_compat.sandbox_engine import SandboxConfig, SandboxEngine
from market_simulator.replay.replay_source import ReplayDataSource
from market_simulator.simulator.exchange import SimulatedExchange, SimulatedExchangeConfig
from market_simulator.simulator.fee_model import ZeroFeeModel
from market_simulator.simulator.matching_engine import OrderBookDepthEngine, _walk_levels
from market_simulator.simulator.trigger_engine import StandardTriggerEngine

D = Decimal
PAIR = "BTC-USDT"


def test_float_product_needs_more_than_128_digits_and_is_exact() -> None:
    a, b = D(0.01), D(1e-8)  # float-derived: ~55 and ~50 digits
    product = exact_mul(a, b)
    assert Fraction(product) == Fraction(a) * Fraction(b)
    assert len(product.as_tuple().digits) > 100


def test_exact_add_sub_are_exact_across_exponent_spans() -> None:
    assert exact_add(D("1E+12"), D("-1E-18")) == D("999999999999.999999999999999999")
    assert exact_sub(D("1E+12"), D("1E-18")) == D("999999999999.999999999999999999")
    assert exact_sub(D("0"), D("5")) == D("-5")


def test_pathological_span_raises_instead_of_rounding() -> None:
    with pytest.raises(ArithmeticError):
        exact_add(D("1E-999999"), D("1E+999999"))
    assert MAX_EXACT_DIGITS >= 1000


def test_sum_of_many_float_derived_products_is_exact() -> None:
    levels = [(D(100 + i * 0.1), D(0.01 * (i + 1))) for i in range(60)]
    filled, cost, consumed, remaining = _walk_levels(levels, D(10_000))
    assert len(consumed) == 60
    assert Fraction(filled) == sum(Fraction(q) for _, q in levels)
    assert Fraction(cost) == sum(Fraction(p) * Fraction(q) for p, q in levels)
    assert Fraction(remaining) == Fraction(10_000) - Fraction(filled)
    assert len(cost.as_tuple().digits) > 100  # far beyond the default 28-digit context


def _float_depth_exchange() -> SimulatedExchange:
    ex = SimulatedExchange(
        config=SimulatedExchangeConfig(
            name="x",
            trading_pairs=[PAIR],
            initial_balances={"USDT": D("100000"), "BTC": D("2")},
        ),
        matching_engine=OrderBookDepthEngine(),
        fee_model=ZeroFeeModel(),
        trigger_engine=StandardTriggerEngine(),
    )
    ex.get_order_book(PAIR).apply_snapshot(
        bids=[(D(99.9), D(0.5))],
        asks=[(D(100.1), D(0.0123)), (D(100.3), D(0.0456)), (D(100.7), D(0.5))],
    )
    ex.ready = True
    return ex


def test_float_derived_depth_fills_without_raising_and_debits_exactly() -> None:
    ex = _float_depth_exchange()
    fills: list[tuple[Decimal, Decimal]] = []
    from market_simulator.core.events import MarketEvent

    ex.add_listener(MarketEvent.OrderFilled, lambda e: fills.append((e.fill_price, e.fill_amount)))
    ex.buy(PAIR, D("0.02"), OrderType.MARKET, D("0"))
    (fill,) = fills
    assert fill[1] == D("0.02")
    asks = dict(ex.get_order_book(PAIR).get_depth(TradeType.SELL))
    # First level fully consumed, second reduced by the exact remainder.
    assert D(100.1) not in asks
    assert Fraction(asks[D(100.3)]) == Fraction(D(0.0456)) - (
        Fraction(D("0.02")) - Fraction(D(0.0123))
    )


def test_replay_runner_over_float_derived_depth_completes() -> None:
    config = SandboxConfig(
        tick_interval=1.0,
        exchanges=[
            SimulatedExchangeConfig(
                name="sim",
                trading_pairs=[PAIR],
                initial_balances={"USDT": D("100000"), "BTC": D("2")},
            )
        ],
        matching_engine=OrderBookDepthEngine(),
        fee_model=ZeroFeeModel(),
    )
    engine = SandboxEngine(config)
    source = ReplayDataSource()
    source.add_order_book_snapshots(
        [
            {
                "timestamp": 1.0 + i,
                "trading_pair": PAIR,
                "bids": [(D(99.9) - D(i * 0.1), D(0.5))],
                "asks": [
                    (D(100.1) + D(i * 0.1), D(0.0123)),
                    (D(100.3) + D(i * 0.1), D(0.0456)),
                    (D(100.7) + D(i * 0.1), D(0.5)),
                ],
            }
            for i in range(4)
        ]
    )
    engine.add_replay_data("sim", source)
    placed = [False]

    def on_tick(timestamp: float, connectors: dict) -> None:  # type: ignore[type-arg]
        if not placed[0]:
            placed[0] = True
            connectors["sim"].sim_exchange.buy(PAIR, D("0.02"), OrderType.MARKET, D("0"))

    result = engine.run(on_tick=on_tick)
    assert result.orders_filled == 1
    assert result.ticks_processed > 0


def _ordinary_levels() -> list[tuple[Decimal, Decimal]]:
    return [(D("100") + D(i) / D(10), D("0.5") + D(i) / D(100)) for i in range(100)]


def test_ordinary_decimal_depth_takes_the_fast_path_only() -> None:
    levels = _ordinary_levels()
    fast_before, fallback_before = STATS["fast"], STATS["fallback"]
    for _ in range(50):
        _walk_levels(levels, D("1000"))
    assert STATS["fallback"] == fallback_before  # no exact-path recomputation
    assert STATS["fast"] - fast_before == 50


def test_fast_and_exact_paths_agree_on_float_derived_depth() -> None:
    levels = [(D(100 + i * 0.1), D(0.01 * (i + 1))) for i in range(40)]
    # Default precision rounds -> fallback to the exact path.
    fallback_before = STATS["fallback"]
    exact_result = _walk_levels(levels, D(10_000))
    assert STATS["fallback"] == fallback_before + 1
    # Ambient precision large enough to be exact -> fast path.
    fast_before = STATS["fast"]
    with localcontext() as ctx:
        ctx.prec = 600
        fast_result = _walk_levels(levels, D(10_000))
    assert STATS["fast"] == fast_before + 1
    assert fast_result == exact_result
    assert Fraction(exact_result[1]) == sum(Fraction(p) * Fraction(q) for p, q in levels)


def test_exact_eval_falls_back_when_rounding_would_occur() -> None:
    def fn(add, sub, mul):  # type: ignore[no-untyped-def]
        return mul(D("1.00000000000000000000000001"), D("1.00000000000000000000000001"))

    before = STATS["fallback"]
    assert exact_eval(fn) == D("1.0000000000000000000000000200000000000000000000000001")
    assert STATS["fallback"] == before + 1


def test_sandbox_pnl_notional_equals_the_balance_delta() -> None:
    config = SandboxConfig(
        tick_interval=1.0,
        exchanges=[
            SimulatedExchangeConfig(
                name="sim",
                trading_pairs=[PAIR],
                initial_balances={"USDT": D("100000"), "BTC": D("2")},
            )
        ],
        matching_engine=OrderBookDepthEngine(),
        fee_model=ZeroFeeModel(),
    )
    engine = SandboxEngine(config)
    source = ReplayDataSource()
    source.add_order_book_snapshots(
        [
            {
                "timestamp": 1.0 + i,
                "trading_pair": PAIR,
                "bids": [(D("1"), D("10"))],
                "asks": [(D("3"), D("2")), (D("4"), D("1"))],
            }
            for i in range(3)
        ]
    )
    engine.add_replay_data("sim", source)
    placed = [False]

    def on_tick(timestamp: float, connectors: dict) -> None:  # type: ignore[type-arg]
        if not placed[0]:
            placed[0] = True
            connectors["sim"].sim_exchange.buy(PAIR, D("3"), OrderType.MARKET, D("0"))

    with localcontext() as ctx:
        ctx.prec = 4  # VWAP 10/3 -> 3.333; 3 x 3.333 would be 9.999, not 10
        result = engine.run(on_tick=on_tick)
    delta = exact_sub(D("100000"), result.final_balances["sim"]["USDT"])
    assert delta == D("10")
    assert result.total_pnl == -delta


def test_tape_matcher_breakdown_sets_the_settled_quote_without_debiting_the_book() -> None:
    from market_simulator.core.types import MatchResult
    from market_simulator.simulator.matching_engine import MatchingEngine

    class _TapeEngine(MatchingEngine):
        def check_and_match(self, order, order_book):  # type: ignore[no-untyped-def]
            return None

        def match_trade(self, trading_pair, price, amount, aggressor_side, orders):  # type: ignore[no-untyped-def]
            return [
                (
                    order,
                    MatchResult(
                        D("10") / D("3"),  # reported VWAP (rounded)
                        D("3"),
                        consumed_levels=((D("3"), D("2")), (D("4"), D("1"))),
                    ),
                )
                for order in orders
            ]

    ex = SimulatedExchange(
        config=SimulatedExchangeConfig(
            name="x",
            trading_pairs=[PAIR],
            initial_balances={"USDT": D("1000"), "BTC": D("2")},
        ),
        matching_engine=_TapeEngine(),
        fee_model=ZeroFeeModel(),
        trigger_engine=StandardTriggerEngine(),
    )
    book = ex.get_order_book(PAIR)
    book.apply_snapshot(bids=[(D("1"), D("5"))], asks=[(D("3"), D("2")), (D("4"), D("1"))])
    ex.ready = True
    asks_before = book.get_depth(TradeType.SELL)
    ex.buy(PAIR, D("3"), OrderType.LIMIT, D("5"))
    usdt_before = ex.get_balance("USDT")
    ex.process_trade(PAIR, D("3"), D("3"), TradeType.SELL)
    assert usdt_before - ex.get_balance("USDT") == D("10")  # 2*3 + 1*4, not 3 x rounded VWAP
    assert book.get_depth(TradeType.SELL) == asks_before  # tape path still does not debit


def test_fast_path_enforces_the_digit_cap_like_the_sized_path() -> None:
    big = D("1" + "0" * 1000)  # 1001 digits
    with pytest.raises(ArithmeticError):
        exact_add(big, D(1))  # sized path
    with localcontext() as ctx:
        ctx.prec = 1100  # fast path could hold the result: it must still raise
        with pytest.raises(ArithmeticError):
            exact_eval(lambda add, sub, mul: add(big, D(1)))
        # Below the cap the same call is fine on the fast path.
        below = D("1" + "0" * 900)
        assert exact_eval(lambda add, sub, mul: add(below, D(1))) == D("1" + "0" * 899 + "1")


def test_canonical_bridge_round_trips_exact_filled_quote() -> None:
    from market_simulator.hb_compat.canonical import (
        in_flight_order_from_canonical,
        in_flight_order_to_canonical,
    )

    order = InFlightOrder(
        client_order_id="o1",
        trading_pair=PAIR,
        order_type=OrderType.MARKET,
        trade_type=TradeType.BUY,
        amount=D("6"),
        price=D("0"),
        status=OrderStatus.FILLED,
    )
    order.commit_fill(order.plan_fill(D("11") / D("6"), D("6"), D("0"), quote_value=D("11")))
    assert order.filled_quote == D("11")
    canonical = in_flight_order_to_canonical(order)
    assert canonical.executed_amount_quote == D("11")  # exact, not VWAP x amount (rounded)
    restored = in_flight_order_from_canonical(canonical)
    assert restored.filled_quote == D("11")
    assert restored.filled_amount == D("6")
