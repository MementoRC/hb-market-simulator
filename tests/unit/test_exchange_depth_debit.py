"""Multi-level depth fills debit each consumed level, not just the VWAP price (#116)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from market_simulator.core.events import MarketEvent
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
    engine: MatchingEngine, bids: list[tuple[Decimal, Decimal]], asks: list[tuple[Decimal, Decimal]]
) -> tuple[SimulatedExchange, list[tuple[Decimal, Decimal]]]:
    ex = SimulatedExchange(
        config=SimulatedExchangeConfig(
            name="x",
            trading_pairs=[PAIR],
            initial_balances={"USDT": D("10000000"), "BTC": D("100")},
        ),
        matching_engine=engine,
        fee_model=ZeroFeeModel(),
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
