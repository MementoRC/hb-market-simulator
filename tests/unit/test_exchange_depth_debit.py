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


def test_late_planning_failure_leaves_everything_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The balance plan is computed before the order plan; the order plan then fails.
    import market_simulator.core.types as types_module

    ex, events = _trapping_exchange([(D("101"), D("5"))])
    ex.sell(PAIR, D("1"), OrderType.LIMIT, D("100"))
    events.clear()
    before = _state(ex)

    def boom(fn: object) -> object:
        raise ArithmeticError("order plan boom")

    monkeypatch.setattr(types_module, "exact_eval", boom)
    with pytest.raises(ArithmeticError, match="order plan boom"):
        ex.process_tick(1.0)
    assert _state(ex) == before
    assert events == []


def test_balances_stay_exact_beyond_default_precision() -> None:
    ex, events = _trapping_exchange([(D("101"), D("5"))])
    ex.sell(PAIR, D("1"), OrderType.LIMIT, D("100"))
    ex.process_tick(1.0)
    # 30-digit quote balance + 101: exact, not rounded to 28 digits.
    assert ex.get_balance("USDT") == D("123456789012345678901234567991")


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


def test_partial_fill_does_not_compute_completed_quote_amount() -> None:
    ex, _ = _exchange(OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("1"))])
    order_id = ex.buy(PAIR, D("5"), OrderType.MARKET, D("0"))
    order = ex.in_flight_orders[order_id]
    assert order.status == OrderStatus.PARTIALLY_FILLED
    plan = ex._prepare_fill(order, D("101"), D("1"), None, False, None, None)
    # Fills 1 more of the remaining 4: still partial, so no completed amount is computed.
    assert plan is not None and plan.completed_quote_amount is None


def _full_state(ex: SimulatedExchange) -> tuple[object, ...]:
    orders = {
        oid: (o.status, o.filled_amount, o.filled_price, o.fee_paid)
        for oid, o in ex.in_flight_orders.items()
    }
    return (
        dict(ex.get_all_balances()),
        ex.get_available_balance("USDT"),
        ex.get_available_balance("BTC"),
        orders,
        _asks(ex),
        _bids(ex),
        ex.get_order_book(PAIR).last_trade_price,
        dict(ex._last_fill_epoch),
        ex._trade_counter,
    )


def _resting_buy_exchange(
    engine: MatchingEngine, fee_model: ZeroFeeModel | None = None, amount: str = "1"
) -> tuple[SimulatedExchange, list[object]]:
    """Exchange with one resting limit buy that fills on the next tick; records all events."""
    ex, _ = _exchange(
        engine, [(D("99"), D("5"))], [(D("101"), D("1")), (D("103"), D("1"))], fee_model=fee_model
    )
    events: list[object] = []
    for tag in (
        MarketEvent.OrderFilled,
        MarketEvent.BuyOrderCompleted,
    ):
        ex.add_listener(tag, events.append)
    ex.buy(PAIR, D(amount), OrderType.LIMIT, D("110"))
    return ex, events


@pytest.mark.parametrize(
    "result",
    [
        # 2-unit fill with a 1-unit breakdown: does not cover the applied quantity.
        MatchResult(D("101"), D("2"), consumed_levels=((D("101"), D("1")),)),
        # Breakdown of only zero-qty levels covers nothing.
        MatchResult(D("101"), D("2"), consumed_levels=((D("101"), D("0")),)),
    ],
    ids=["short-breakdown", "zero-qty-breakdown"],
)
def test_breakdown_must_cover_the_applied_fill(result: MatchResult) -> None:
    ex, events = _resting_buy_exchange(_StubEngine(None), amount="2")
    ex._matching_engine = _StubEngine(result)
    before = _full_state(ex)
    with pytest.raises(ValueError, match="breakdown covers"):
        ex.process_tick(1.0)
    assert _full_state(ex) == before
    assert events == []


def test_trimming_that_yields_a_zero_price_is_rejected() -> None:
    # Order wants 1; the breakdown's first (zero-priced) level alone covers it, so the
    # trimmed VWAP would be 0.
    result = MatchResult(D("50"), D("2"), consumed_levels=((D("0"), D("1")), (D("101"), D("1"))))
    ex, events = _resting_buy_exchange(_StubEngine(None), amount="1")
    ex._matching_engine = _StubEngine(result)
    before = _full_state(ex)
    with pytest.raises(ValueError, match="trimmed fill price"):
        ex.process_tick(1.0)
    assert _full_state(ex) == before
    assert events == []


def test_empty_breakdown_keeps_single_level_behaviour() -> None:
    ex, events = _resting_buy_exchange(_StubEngine(None), amount="1")
    ex._matching_engine = _StubEngine(MatchResult(D("101"), D("1"), consumed_levels=()))
    ex.process_tick(1.0)
    assert len(events) == 2  # OrderFilled + BuyOrderCompleted
    assert _asks(ex) == {D("101"): D("1"), D("103"): D("1")}  # empty breakdown debits nothing


def test_token_balance_construction_failure_leaves_state_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import market_simulator.simulator.balance_manager as bm_module

    ex, events = _resting_buy_exchange(OrderBookDepthEngine())
    # No BTC entry: the fill must allocate one.
    ex._balance_manager.set_initial_balances({"USDT": D("10000000")})
    ex._balance_manager.lock_collateral("USDT", D("110"))
    before = _full_state(ex)

    def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("token boom")

    monkeypatch.setattr(bm_module, "TokenBalance", boom)
    with pytest.raises(RuntimeError, match="token boom"):
        ex.process_tick(1.0)
    assert _full_state(ex) == before
    assert events == []


def test_order_one_ulp_short_of_complete_stays_partially_filled() -> None:
    # 1e12 order filled with 1e12 - 1e-18: needs 30 digits; must not round to complete.
    engine = _StubEngine(MatchResult(D("0.00001"), D("999999999999.999999999999999999")))
    ex, _ = _exchange(engine, [(D("99"), D("5"))], [(D("101"), D("5"))])
    completed: list[object] = []
    ex.add_listener(MarketEvent.BuyOrderCompleted, completed.append)
    order_id = ex.buy(PAIR, D("1E+12"), OrderType.MARKET, D("0"))
    order = ex.in_flight_orders[order_id]
    assert order.status == OrderStatus.PARTIALLY_FILLED
    assert order.filled_amount == D("999999999999.999999999999999999")
    assert order.remaining_amount == D("1E-18")
    assert completed == []


def test_normal_full_fill_still_completes_with_exact_quote_amount() -> None:
    ex, _ = _exchange(OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("5"))])
    completed: list[object] = []
    ex.add_listener(MarketEvent.BuyOrderCompleted, completed.append)
    _buy(ex, "2")
    (event,) = completed
    assert event.quote_amount == D("202")  # type: ignore[attr-defined]
    assert event.base_amount == D("2")  # type: ignore[attr-defined]


def test_fee_currency_lookup_failure_leaves_state_unchanged() -> None:
    class _Fee:
        total_flat_fee = D("0")

        @property
        def flat_fees(self) -> list[object]:
            raise RuntimeError("fee boom")

    class _BoomFeeModel(ZeroFeeModel):
        def calculate_fee(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            return _Fee()

    ex, events = _resting_buy_exchange(OrderBookDepthEngine(), _BoomFeeModel())
    before = _full_state(ex)
    with pytest.raises(RuntimeError, match="fee boom"):
        ex.process_tick(1.0)
    assert _full_state(ex) == before
    assert events == []


@pytest.mark.parametrize("cls_name", ["OrderFilledEvent", "OrderCompletedEvent"])
def test_event_payload_construction_failure_leaves_state_unchanged(
    monkeypatch: pytest.MonkeyPatch, cls_name: str
) -> None:
    import market_simulator.simulator.exchange as exchange_module

    ex, events = _resting_buy_exchange(OrderBookDepthEngine())
    before = _full_state(ex)

    def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("payload boom")

    monkeypatch.setattr(exchange_module, cls_name, boom)
    with pytest.raises(RuntimeError, match="payload boom"):
        ex.process_tick(1.0)
    assert _full_state(ex) == before
    assert events == []


def test_sub_precision_level_is_consumed_not_lost() -> None:
    tiny = D("1E-29")  # 1 + 1E-29 needs 30 digits: lost at default precision 28
    ex, fills = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("1")), (D("103"), tiny)]
    )
    _buy(ex, "2")
    assert _asks(ex) == {}
    assert fills[0][1] == D("1.00000000000000000000000000001")


@pytest.mark.parametrize(
    "result",
    [
        MatchResult(D("101"), D("1"), consumed_levels=((D("101"), D("-1")),)),
        MatchResult(D("101"), D("1"), consumed_levels=((D("101"), D("Infinity")),)),
        MatchResult(D("101"), D("1"), consumed_levels=((D("NaN"), D("1")),)),
        MatchResult(D("NaN"), D("1"), consumed_levels=((D("101"), D("1")),)),
    ],
    ids=["negative-qty", "inf-qty", "nan-level-price", "nan-fill-price"],
)
def test_invalid_breakdown_is_rejected_with_state_unchanged(result: MatchResult) -> None:
    ex, events = _resting_buy_exchange(_StubEngine(None))
    ex._matching_engine = _StubEngine(result)
    before = _full_state(ex)
    with pytest.raises(ValueError):
        ex.process_tick(1.0)
    assert _full_state(ex) == before
    assert events == []


def test_uncapped_fill_keeps_callers_price_under_higher_precision_and_trapped_inexact() -> None:
    price = D("1." + "2" * 117)  # 118 digits
    qty = D("3.444")  # amounts are quantized to 3 decimals; product has 122 digits > 120
    ex, fills = _exchange(
        _StubEngine(MatchResult(price, qty, consumed_levels=((price, qty),))),
        [(D("99"), D("5"))],
        [(price, qty)],
    )
    with localcontext() as ctx:
        ctx.prec = 200
        ctx.traps[Inexact] = True
        ex.buy(PAIR, qty, OrderType.MARKET, D("0"))
    assert fills == [(price, qty)]
    assert _asks(ex) == {}


def test_depth_fill_settles_on_exact_level_quote_not_rounded_vwap() -> None:
    # 1@1 + 5@2: VWAP = 11/6 (rounded); the debit must be exactly 11.
    ex, fills = _exchange(
        OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("1"), D("1")), (D("2"), D("5"))]
    )
    completed: list[object] = []
    ex.add_listener(MarketEvent.BuyOrderCompleted, completed.append)
    usdt_before, btc_before = ex.get_balance("USDT"), ex.get_balance("BTC")
    order_id = ex.buy(PAIR, D("6"), OrderType.MARKET, D("0"))
    assert usdt_before - ex.get_balance("USDT") == D("11")
    assert ex.get_balance("BTC") - btc_before == D("6")
    order = ex.get_in_flight_order(order_id)
    assert order is not None and order.filled_quote == D("11")
    (event,) = completed
    assert event.quote_amount == D("11")  # type: ignore[attr-defined]
    assert fills[0][0] == D("11") / D("6")  # the reported price is the rounded VWAP


def test_asymmetric_multi_level_sell_credits_exact_quote() -> None:
    bids = [(D("11.7"), D("1.1")), (D("9.3"), D("0.7")), (D("7.1"), D("0.3"))]
    ex, _ = _exchange(OrderBookDepthEngine(), bids, [(D("200"), D("5"))])
    usdt_before = ex.get_balance("USDT")
    ex.sell(PAIR, D("2.1"), OrderType.MARKET, D("0"))
    # 1.1*11.7 + 0.7*9.3 + 0.3*7.1 = 12.87 + 6.51 + 2.13
    assert ex.get_balance("USDT") - usdt_before == D("21.51")


@pytest.mark.parametrize(
    "result",
    [
        # The book's 101 level holds 1; the matcher reports consuming 2.
        MatchResult(D("101"), D("2"), consumed_levels=((D("101"), D("2")),)),
        MatchResult(D("150"), D("2"), consumed_levels=((D("150"), D("2")),)),
    ],
    ids=["over-consumed-level", "missing-level"],
)
def test_matcher_over_consumption_or_missing_level_is_rejected(result: MatchResult) -> None:
    ex, events = _resting_buy_exchange(_StubEngine(None), amount="2")
    ex._matching_engine = _StubEngine(result)
    before = _full_state(ex)
    with pytest.raises(ValueError):
        ex.process_tick(1.0)
    assert _full_state(ex) == before
    assert events == []


def test_cancel_failure_leaves_order_open_and_emits_nothing() -> None:
    price = D("1" + "0" * 599)  # 600-digit price
    ex, _ = _exchange(OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("2" + "0" * 599), D("5"))])
    ex._balance_manager.set_initial_balances({"USDT": D("1E+700"), "BTC": D("100")})
    cancelled: list[object] = []
    ex.add_listener(MarketEvent.OrderCancelled, cancelled.append)
    ex._trading_rules.clear()  # no price/amount quantization of the 600-digit price
    order_id = ex.buy(PAIR, D("1"), OrderType.LIMIT, price)
    order = ex.in_flight_orders[order_id]
    order.filled_amount = D("1E-500")  # partially filled: remaining needs 500+ digits
    order.status = OrderStatus.PARTIALLY_FILLED
    before = (order.status, ex._balance_manager._balances["USDT"].locked)
    with pytest.raises(ArithmeticError):
        ex.cancel(PAIR, order_id)
    assert (order.status, ex._balance_manager._balances["USDT"].locked) == before
    assert order.is_open
    assert cancelled == []


def test_conditional_release_planning_failure_keeps_parent_open_and_places_no_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, events = _trapping_exchange([(D("99"), D("1")), (D("97"), D("1")), (D("95"), D("5"))])
    ex.sell(PAIR, D("2"), OrderType.STOP_LOSS, D("0"), trigger_price=D("99"))
    events.clear()
    before = _state(ex)
    (parent,) = ex.in_flight_orders.values()
    orders_before = dict(ex._order_tracker.all_orders)

    def boom(currency: str, amount: Decimal) -> object:
        raise ArithmeticError("release boom")

    monkeypatch.setattr(ex._balance_manager, "plan_release", boom)
    with pytest.raises(ArithmeticError, match="release boom"):
        ex.process_tick(1.0)
    assert parent.status == OrderStatus.OPEN
    assert _state(ex) == before
    assert ex._order_tracker.all_orders == orders_before  # no child was placed
    assert events == []


def test_cancel_still_releases_collateral_and_emits() -> None:
    ex, _ = _exchange(OrderBookDepthEngine(), [(D("99"), D("5"))], [(D("101"), D("5"))])
    cancelled: list[object] = []
    ex.add_listener(MarketEvent.OrderCancelled, cancelled.append)
    order_id = ex.buy(PAIR, D("1"), OrderType.LIMIT, D("90"))
    assert ex.get_available_balance("USDT") == D("10000000") - D("90")
    ex.cancel(PAIR, order_id)
    assert ex.get_available_balance("USDT") == D("10000000")
    assert len(cancelled) == 1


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
