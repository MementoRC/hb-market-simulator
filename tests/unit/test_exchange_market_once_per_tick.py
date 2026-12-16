"""A MARKET order matches at most once per tick; its remainder waits for the next tick."""

from __future__ import annotations

from decimal import Decimal

from market_simulator.core.events import MarketEvent
from market_simulator.core.types import InFlightOrder, MatchResult, OrderType
from market_simulator.simulator.exchange import SimulatedExchange, SimulatedExchangeConfig
from market_simulator.simulator.fee_model import ZeroFeeModel
from market_simulator.simulator.matching_engine import MatchingEngine
from market_simulator.simulator.order_book import SimulatedOrderBook
from market_simulator.simulator.trigger_engine import StandardTriggerEngine

PAIR = "BTC-USDT"
D = Decimal


class _OnePerMatchEngine(MatchingEngine):
    """Each match fills at most 1 BTC: models the depth available at one record."""

    def check_and_match(
        self, order: InFlightOrder, order_book: SimulatedOrderBook
    ) -> MatchResult | None:
        if order.remaining_amount <= 0:
            return None
        amount = min(order.remaining_amount, D("1"))
        return MatchResult(
            fill_price=D("101"), fill_amount=amount, is_partial=amount < order.remaining_amount
        )


def _exchange() -> tuple[SimulatedExchange, list[Decimal]]:
    ex = SimulatedExchange(
        config=SimulatedExchangeConfig(
            name="x",
            trading_pairs=[PAIR],
            initial_balances={"USDT": D("10000000"), "BTC": D("10")},
        ),
        matching_engine=_OnePerMatchEngine(),
        fee_model=ZeroFeeModel(),
        trigger_engine=StandardTriggerEngine(),
    )
    ex.get_order_book(PAIR).apply_snapshot(bids=[(D("100"), D("50"))], asks=[(D("101"), D("50"))])
    ex.ready = True
    fills: list[Decimal] = []
    ex.add_listener(MarketEvent.OrderFilled, lambda e: fills.append(e.fill_amount))
    return ex, fills


def _stop_buy(ex: SimulatedExchange, amount: str) -> None:
    ex.buy(PAIR, D(amount), OrderType.STOP_LOSS, price=D("101"), trigger_price=D("101"))


class TestMarketFillsOncePerTick:
    def test_market_larger_than_one_record_depth_fills_only_that_depth(self):
        ex, fills = _exchange()
        _stop_buy(ex, "3")

        ex.process_tick(1.0)

        # Matched once at placement (fired child); step 3 of the same tick must not repeat.
        assert fills == [D("1")]

    def test_remainder_fills_on_next_record(self):
        ex, fills = _exchange()
        _stop_buy(ex, "3")

        ex.process_tick(1.0)
        ex.process_tick(2.0)

        assert fills == [D("1"), D("1")]

    def test_total_filled_never_exceeds_order_size(self):
        ex, fills = _exchange()
        _stop_buy(ex, "3")

        for ts in (1.0, 2.0, 3.0, 4.0, 5.0):
            ex.process_tick(ts)

        assert fills == [D("1"), D("1"), D("1")]
        assert sum(fills, D("0")) == D("3")
