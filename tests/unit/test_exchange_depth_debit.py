"""Multi-level depth fills debit each consumed level, not just the VWAP price (#116)."""

from __future__ import annotations

from decimal import Decimal, Inexact, localcontext

import pytest

from market_simulator.core.events import MarketEvent, SimulatorEvent
from market_simulator.core.types import (
    InFlightOrder,
    MatchResult,
    OrderStatus,
    OrderType,
    TradeType,
)
from market_simulator.simulator.exchange import SimulatedExchange, SimulatedExchangeConfig
from market_simulator.simulator.fee_model import ZeroFeeModel
from market_simulator.simulator.matching_engine import MatchingEngine, OrderBookDepthEngine
from market_simulator.simulator.order_book import SimulatedOrderBook
from market_simulator.simulator.trigger_engine import StandardTriggerEngine

PAIR = "BTC-USDT"
D = Decimal


def _exchange(
    engine: MatchingEngine,
    bids: list[tuple[Decimal, Decimal]],
    asks: list[tuple[Decimal, Decimal]],
    fee_model: ZeroFeeModel | None = None,
) -> tuple[SimulatedExchange, list[tuple[Decimal, Decimal]]]:
    ex = SimulatedExchange(
        config=SimulatedExchangeConfig(
            name="x",
            trading_pairs=[PAIR],
            initial_balances={"USDT": D("10000000"), "BTC": D("100")},
        ),
        matching_engine=engine,
        fee_model=fee_model or ZeroFeeModel(),
        trigger_engine=StandardTriggerEngine(),
    )
    ex.get_order_book(PAIR).apply_snapshot(bids=bids, asks=asks)
    ex.ready = True
    fills: list[tuple[Decimal, Decimal]] = []
    ex.add_listener(MarketEvent.OrderFilled, lambda e: fills.append((e.fill_price, e.fill_amount)))
    return ex, fills


def _buy(ex: SimulatedExchange, amount: str) -> None:
    ex.buy(PAIR, D(amount), OrderType.MARKET, D("0"))


def _sell(ex: SimulatedExchange, amount: str) -> None:
    ex.sell(PAIR, D(amount), OrderType.MARKET, D("0"))


def _asks(ex: SimulatedExchange) -> dict[Decimal, Decimal]:
    return dict(ex.get_order_book(PAIR).get_depth(TradeType.SELL, levels=100))


def _bids(ex: SimulatedExchange) -> dict[Decimal, Decimal]:
    return dict(ex.get_order_book(PAIR).get_depth(TradeType.BUY, levels=100))


def test_buy_spanning_levels_removes_both_ask_levels() -> None:
    ex, fills = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("1")), (D("103"), D("1"))]
    )
    _buy(ex, "2")
    assert fills == [(D("102"), D("2"))]
    assert _asks(ex) == {}


def test_nested_market_order_from_fill_handler_sees_residual_book() -> None:
    ex, fills = _exchange(
        OrderBookDepthEngine(),
        [(D("99"), D("5"))],
        [(D("101"), D("1")), (D("103"), D("1")), (D("105"), D("5"))],
    )
    placed: list[bool] = []

    def on_fill(_event: object) -> None:
        if not placed:
            placed.append(True)
            _buy(ex, "1")

    ex.add_listener(MarketEvent.OrderFilled, on_fill)
    _buy(ex, "2")
    # The nested order must not reuse the consumed 101/103 levels.
    assert fills == [(D("102"), D("2")), (D("105"), D("1"))]
    assert _asks(ex) == {D("105"): D("4")}


def test_buy_partial_last_level_reduced() -> None:
    ex, fills = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("1")), (D("103"), D("2"))]
    )
    _buy(ex, "2")
    assert fills == [(D("102"), D("2"))]
    assert _asks(ex) == {D("103"): D("1")}


def test_sell_spanning_levels_removes_both_bid_levels() -> None:
    ex, fills = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("1")), (D("97"), D("1"))], [(D("110"), D("5"))]
    )
    _sell(ex, "2")
    assert fills == [(D("98"), D("2"))]
    assert _bids(ex) == {}


def test_sell_partial_last_level_reduced() -> None:
    ex, fills = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("1")), (D("97"), D("2"))], [(D("110"), D("5"))]
    )
    _sell(ex, "2")
    assert fills == [(D("98"), D("2"))]
    assert _bids(ex) == {D("97"): D("1")}


def test_second_order_cannot_reuse_consumed_liquidity() -> None:
    ex, fills = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("1")), (D("103"), D("1"))]
    )
    _buy(ex, "2")
    _buy(ex, "1")
    assert fills == [(D("102"), D("2"))]


def test_second_sell_cannot_reuse_consumed_bids() -> None:
    ex, fills = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("1")), (D("97"), D("1"))], [(D("110"), D("5"))]
    )
    _sell(ex, "2")
    _sell(ex, "1")
    assert fills == [(D("98"), D("2"))]


def test_last_trade_price_is_reported_vwap() -> None:
    ex, _ = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("1")), (D("103"), D("1"))]
    )
    _buy(ex, "2")
    assert ex.get_order_book(PAIR).last_trade_price == D("102")


class _NoBreakdownEngine(MatchingEngine):
    """Third-party style matcher: single price, no per-level breakdown."""

    def check_and_match(
        self, order: InFlightOrder, order_book: SimulatedOrderBook
    ) -> MatchResult | None:
        return MatchResult(fill_price=D("101"), fill_amount=order.remaining_amount)


def test_engine_without_breakdown_uses_single_price_debit() -> None:
    ex, fills = _exchange(
        _NoBreakdownEngine(), [(D("99"), D("5"))], [(D("101"), D("5")), (D("103"), D("1"))]
    )
    _buy(ex, "2")
    assert fills == [(D("101"), D("2"))]
    assert _asks(ex) == {D("101"): D("3"), D("103"): D("1")}


class _StubEngine(MatchingEngine):
    """Pluggable matcher reporting a fixed price/qty and breakdown (any object shape)."""

    def __init__(self, result: object) -> None:
        self._result = result

    def check_and_match(self, order: InFlightOrder, order_book: SimulatedOrderBook) -> MatchResult:
        return self._result  # type: ignore[return-value]


def test_capped_fill_debits_only_applied_qty_in_walk_order() -> None:
    # Breakdown sums to 3 but the order only wants 2: cap trims to 101:1 + 103:1.
    levels = ((D("101"), D("1")), (D("103"), D("2")), (D("105"), D("1")))
    ex, fills = _exchange(
        _StubEngine(MatchResult(D("104"), D("3"), consumed_levels=levels)),
        [(D("99"), D("5"))],
        [(D("101"), D("1")), (D("103"), D("2")), (D("105"), D("1"))],
    )
    before = _asks(ex)
    _buy(ex, "2")
    after = _asks(ex)
    assert after == {D("103"): D("1"), D("105"): D("1")}
    debited = sum(before[p] - after.get(p, D("0")) for p in before)
    assert debited == sum(a for _, a in fills) == D("2")


def test_capped_fill_price_is_vwap_of_trimmed_levels() -> None:
    levels = ((D("101"), D("1")), (D("103"), D("2")))
    ex, fills = _exchange(
        _StubEngine(MatchResult(D("104"), D("3"), consumed_levels=levels)),
        [(D("99"), D("5"))],
        [(D("101"), D("1")), (D("103"), D("2"))],
    )
    _buy(ex, "2")
    assert fills == [(D("102"), D("2"))]
    assert ex.get_order_book(PAIR).last_trade_price == D("102")


def test_tiny_partial_debit_reduces_large_level() -> None:
    book = SimulatedOrderBook(PAIR)
    book.apply_snapshot(bids=[], asks=[(D("101"), D("10"))])
    book.apply_trade(D("101"), D("1E-28"), TradeType.BUY)
    level = dict(book.get_depth(TradeType.SELL))[D("101")]
    assert level < D("10")
    assert level == D("9.9999999999999999999999999999")


def test_vwap_price_matching_existing_level_leaves_that_level_alone() -> None:
    odd = D("5.00000000000000000000000000001")  # 30 digits: any rounding would alter it
    levels = ((D("101"), D("1")), (D("103"), D("1")))
    ex, _ = _exchange(
        _StubEngine(MatchResult(D("102"), D("2"), consumed_levels=levels)),
        [(D("99"), D("5"))],
        [(D("101"), D("1")), (D("102"), odd), (D("103"), D("1"))],
    )
    _buy(ex, "2")
    assert _asks(ex) == {D("102"): odd}
    assert ex.get_order_book(PAIR).last_trade_price == D("102")


def test_duck_typed_result_without_consumed_levels_uses_fallback() -> None:
    class _Duck:
        fill_price = D("101")
        fill_amount = D("2")
        is_partial = False

    ex, fills = _exchange(
        _StubEngine(_Duck()), [(D("99"), D("5"))], [(D("101"), D("5")), (D("103"), D("1"))]
    )
    _buy(ex, "2")
    assert fills == [(D("101"), D("2"))]
    assert _asks(ex) == {D("101"): D("3"), D("103"): D("1")}


def test_explicit_empty_breakdown_debits_nothing() -> None:
    # A level exists at the reported price, but the matcher said it consumed none.
    ex, fills = _exchange(
        _StubEngine(MatchResult(D("101"), D("2"), consumed_levels=())),
        [(D("99"), D("5"))],
        [(D("101"), D("5"))],
    )
    _buy(ex, "2")
    assert fills == [(D("101"), D("2"))]
    assert _asks(ex) == {D("101"): D("5")}
    assert ex.get_order_book(PAIR).last_trade_price == D("101")


def test_limit_crossing_fill_does_not_let_next_order_reuse_depth() -> None:
    ex, fills = _exchange(
        OrderBookDepthEngine(),
        [(D("99"), D("5"))],
        [(D("101"), D("1")), (D("103"), D("1")), (D("105"), D("5"))],
    )
    ex.buy(PAIR, D("2"), OrderType.LIMIT, D("110"))
    ex.process_tick(1.0)
    _buy(ex, "1")
    assert fills == [(D("102"), D("2")), (D("105"), D("1"))]


def test_triggered_conditional_fill_does_not_let_next_order_reuse_depth() -> None:
    ex, fills = _exchange(
        OrderBookDepthEngine(),
        [(D("99"), D("1")), (D("97"), D("1")), (D("95"), D("5"))],
        [(D("110"), D("5"))],
    )
    ex.sell(PAIR, D("2"), OrderType.STOP_LOSS, D("0"), trigger_price=D("99"))
    ex.process_tick(1.0)
    _sell(ex, "1")
    assert fills == [(D("98"), D("2")), (D("95"), D("1"))]


def test_failed_book_debit_leaves_state_untouched_and_emits_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import market_simulator.simulator.order_book as ob

    ex, fills = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("1")), (D("103"), D("1"))]
    )
    completed: list[object] = []
    ex.add_listener(MarketEvent.BuyOrderCompleted, completed.append)
    balances_before = dict(ex.get_all_balances())
    asks_before = _asks(ex)
    last_before = ex.get_order_book(PAIR).last_trade_price

    real = ob._exact_sub
    calls: list[int] = []

    def flaky(a: Decimal, b: Decimal) -> Decimal:
        calls.append(1)
        if len(calls) == 2:  # first level debit succeeds, second raises
            raise ArithmeticError("forced")
        return real(a, b)

    monkeypatch.setattr(ob, "_exact_sub", flaky)
    with pytest.raises(ArithmeticError):
        _buy(ex, "2")

    assert len(calls) == 2
    assert fills == [] and completed == []
    assert ex.get_all_balances() == balances_before
    assert _asks(ex) == asks_before
    assert ex.get_order_book(PAIR).last_trade_price == last_before
    for order in ex.in_flight_orders.values():
        assert order.filled_amount == D("0")


def test_precision_cap_raises_and_leaves_state_untouched() -> None:
    huge = D("1E+1500")
    levels = ((D("101"), D("1E-1500")), (D("103"), D("1")))
    ex, fills = _exchange(
        _StubEngine(MatchResult(D("102"), D("1"), consumed_levels=levels)),
        [(D("99"), D("5"))],
        [(D("101"), huge), (D("103"), D("1"))],
    )
    balances_before = dict(ex.get_all_balances())
    asks_before = _asks(ex)
    with pytest.raises(ArithmeticError):
        _buy(ex, "1")
    assert fills == []
    assert ex.get_all_balances() == balances_before
    assert _asks(ex) == asks_before


_HUGE_QUOTE = D("123456789012345678901234567890")  # 30 digits: any credit exceeds prec 28


def _trapping_exchange(
    bids: list[tuple[Decimal, Decimal]],
    engine: MatchingEngine | None = None,
) -> tuple[SimulatedExchange, list[tuple[str, object]]]:
    ex, _ = _exchange(engine or OrderBookDepthEngine(), bids, [(D("110"), D("5"))])
    ex._balance_manager.set_initial_balances({"USDT": _HUGE_QUOTE, "BTC": D("100")})
    events: list[tuple[str, object]] = []
    for tag in (
        MarketEvent.OrderFilled,
        MarketEvent.SellOrderCreated,
        MarketEvent.SellOrderCompleted,
        SimulatorEvent.OrderTriggered,
    ):
        ex.add_listener(tag, lambda e, t=tag.name: events.append((t, e)))
    return ex, events


def _state(ex: SimulatedExchange) -> tuple[object, ...]:
    orders = {
        oid: (o.status, o.filled_amount, o.filled_price, o.fee_paid)
        for oid, o in ex.in_flight_orders.items()
    }
    return (
        dict(ex.get_all_balances()),
        ex.get_available_balance("BTC"),
        ex.get_available_balance("USDT"),
        orders,
        _bids(ex),
        ex.get_order_book(PAIR).last_trade_price,
    )


def test_trapped_inexact_on_commit_values_leaves_everything_unchanged() -> None:
    # A resting limit sell fills on the tick; the quote credit is inexact under the trap.
    ex, events = _trapping_exchange([(D("101"), D("5"))])
    ex.sell(PAIR, D("1"), OrderType.LIMIT, D("100"))
    events.clear()
    before = _state(ex)
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        with pytest.raises(Inexact):
            ex.process_tick(1.0)
    assert _state(ex) == before
    assert events == []


def test_failed_market_order_leaves_no_order_collateral_or_event() -> None:
    ex, events = _trapping_exchange([(D("101"), D("5"))])
    before = _state(ex)
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        with pytest.raises(Inexact):
            _sell(ex, "1")
    assert ex._order_tracker.all_orders == {}
    assert _state(ex) == before
    assert events == []


def test_failed_conditional_child_fill_keeps_parent_open() -> None:
    ex, events = _trapping_exchange([(D("99"), D("1")), (D("97"), D("1")), (D("95"), D("5"))])
    ex.sell(PAIR, D("2"), OrderType.STOP_LOSS, D("0"), trigger_price=D("99"))
    events.clear()
    before = _state(ex)
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        with pytest.raises(Inexact):
            ex.process_tick(1.0)
    assert _state(ex) == before
    (parent,) = ex.in_flight_orders.values()
    assert parent.status == OrderStatus.OPEN
    assert events == []


class _CountingFee(ZeroFeeModel):
    def __init__(self) -> None:
        self.calls = 0

    def calculate_fee(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        self.calls += 1
        return super().calculate_fee(*args, **kwargs)  # type: ignore[arg-type]


class _CountingEngine(OrderBookDepthEngine):
    def __init__(self) -> None:
        self.match_calls = 0

    def check_and_match(self, order, order_book):  # type: ignore[no-untyped-def]
        self.match_calls += 1
        return super().check_and_match(order, order_book)


def test_market_order_calls_matcher_and_fee_model_exactly_once() -> None:
    engine, fee = _CountingEngine(), _CountingFee()
    ex, fills = _exchange(engine, [(D("99"), D("5"))], [(D("101"), D("5"))], fee_model=fee)
    _buy(ex, "1")
    assert fills == [(D("101"), D("1"))]
    assert (engine.match_calls, fee.calls) == (1, 1)


def test_conditional_child_calls_matcher_and_fee_model_exactly_once() -> None:
    engine, fee = _CountingEngine(), _CountingFee()
    ex, fills = _exchange(engine, [(D("99"), D("5"))], [(D("110"), D("5"))], fee_model=fee)
    ex.sell(PAIR, D("2"), OrderType.STOP_LOSS, D("0"), trigger_price=D("99"))
    engine.match_calls = 0  # placing the parent does not match
    ex.process_tick(1.0)
    assert fills == [(D("99"), D("2"))]
    assert (engine.match_calls, fee.calls) == (1, 1)


class _RegistrationAwareEngine(MatchingEngine):
    """Matches only orders already registered via on_order_placed."""

    def __init__(self) -> None:
        self._registered: set[int] = set()
        self.attempts = 0

    def on_order_placed(self, order: InFlightOrder) -> None:
        self._registered.add(id(order))

    def check_and_match(self, order: InFlightOrder, order_book: SimulatedOrderBook):  # type: ignore[no-untyped-def]
        if id(order) not in self._registered:
            return None
        self.attempts += 1
        return MatchResult(fill_price=D("101"), fill_amount=order.remaining_amount)


def test_registered_order_whose_fill_fails_is_rolled_back() -> None:
    engine = _RegistrationAwareEngine()
    ex, events = _trapping_exchange([(D("101"), D("5"))], engine)
    before = _state(ex)
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        with pytest.raises(Inexact):
            _sell(ex, "1")
    assert engine.attempts == 1  # the matcher did see the registered order, once
    assert ex._order_tracker.all_orders == {}
    assert _state(ex) == before
    assert events == []


def test_one_unit_buy_with_trapped_inexact_rolls_back_cleanly() -> None:
    ex, _ = _exchange(OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("100"), D("5"))])
    ex._balance_manager.set_initial_balances({"USDT": D("1E-40"), "BTC": D("100")})
    created: list[object] = []
    ex.add_listener(MarketEvent.BuyOrderCreated, created.append)
    ex.add_listener(MarketEvent.OrderFilled, created.append)
    before = (dict(ex.get_all_balances()), ex.get_available_balance("USDT"), _asks(ex))
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        with pytest.raises(Inexact):
            _buy(ex, "1")
    assert ex._order_tracker.all_orders == {}
    assert (dict(ex.get_all_balances()), ex.get_available_balance("USDT"), _asks(ex)) == before
    assert created == []


def test_conditional_buy_child_failure_leaves_parent_open() -> None:
    ex, _ = _exchange(OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("100"), D("5"))])
    ex._balance_manager.set_initial_balances(
        {"USDT": D("1000.0000000000000000000000000001"), "BTC": D("100")}
    )
    seen: list[object] = []
    for tag in (
        SimulatorEvent.OrderTriggered,
        MarketEvent.BuyOrderCreated,
        MarketEvent.OrderFilled,
    ):
        ex.add_listener(tag, seen.append)
    ex.buy(PAIR, D("1"), OrderType.STOP_LOSS, D("0"), trigger_price=D("100"))
    (parent,) = ex.in_flight_orders.values()
    locked_before = ex._balance_manager.get_locked("USDT")
    seen.clear()
    with localcontext() as ctx:
        ctx.traps[Inexact] = True
        with pytest.raises(Inexact):
            ex.process_tick(1.0)
    assert parent.status == OrderStatus.OPEN
    assert list(ex.in_flight_orders.values()) == [parent]
    assert ex._balance_manager.get_locked("USDT") == locked_before
    assert seen == []


def test_partial_fill_does_not_compute_completed_quote_amount() -> None:
    ex, _ = _exchange(OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("1"))])
    order_id = ex.buy(PAIR, D("5"), OrderType.MARKET, D("0"))
    order = ex.in_flight_orders[order_id]
    assert order.status == OrderStatus.PARTIALLY_FILLED
    plan = ex._prepare_fill(order, D("101"), D("1"), None, False, None, None)
    # Fills 1 more of the remaining 4: still partial, so no completed amount is computed.
    assert plan is not None and plan.completed_quote_amount is None


def test_match_result_consumed_levels_defaults_to_none() -> None:
    assert MatchResult(fill_price=D("1"), fill_amount=D("1")).consumed_levels is None


@pytest.mark.parametrize("side", [TradeType.BUY, TradeType.SELL])
def test_depth_engine_reports_breakdown(side: TradeType) -> None:
    book = SimulatedOrderBook(PAIR)
    book.apply_snapshot(
        bids=[(D("99"), D("1")), (D("97"), D("2"))], asks=[(D("101"), D("1")), (D("103"), D("2"))]
    )
    order = InFlightOrder(
        client_order_id="o1",
        trading_pair=PAIR,
        order_type=OrderType.MARKET,
        trade_type=side,
        amount=D("2"),
        price=D("0"),
        status=OrderStatus.OPEN,
    )
    result = OrderBookDepthEngine().check_and_match(order, book)
    assert result is not None
    expected = (
        ((D("101"), D("1")), (D("103"), D("1")))
        if side == TradeType.BUY
        else ((D("99"), D("1")), (D("97"), D("1")))
    )
    assert result.consumed_levels == expected
