"""A MARKET order matches at most once per tick; its remainder waits for the next tick."""

from __future__ import annotations

import contextlib
from decimal import Decimal

from market_simulator.core.events import MarketEvent
from market_simulator.core.types import InFlightOrder, MatchResult, OrderType, TradeType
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


class _BothHooksEngine(MatchingEngine):
    """Fills a LIMIT order for 1 BTC from BOTH hooks (trade and tick) on every call."""

    def check_and_match(
        self, order: InFlightOrder, order_book: SimulatedOrderBook
    ) -> MatchResult | None:
        if order.remaining_amount <= 0:
            return None
        return MatchResult(fill_price=D("101"), fill_amount=D("1"), is_partial=True)

    def match_trade(self, trading_pair, price, amount, aggressor_side, orders):
        return [
            (o, MatchResult(fill_price=price, fill_amount=D("1"), is_partial=True))
            for o in orders
            if o.remaining_amount > 0
        ]


class TestOncePerRecordAcrossPlacementAndHooks:
    def test_market_placed_before_tick_does_not_fill_twice_in_one_record(self):
        ex, fills = _exchange()
        ex.buy(PAIR, D("3"), OrderType.MARKET, price=D("101"))  # on_tick-style, before the tick

        ex.process_tick(1.0)

        assert fills == [D("1")]

    def test_market_placed_before_tick_remainder_fills_on_next_record(self):
        ex, fills = _exchange()
        ex.buy(PAIR, D("3"), OrderType.MARKET, price=D("101"))

        ex.process_tick(1.0)
        ex.process_tick(2.0)

        assert fills == [D("1"), D("1")]

    def test_market_placed_after_record_is_matched_by_next_record(self):
        ex, fills = _exchange()
        ex.process_tick(1.0)
        ex.buy(PAIR, D("3"), OrderType.MARKET, price=D("101"))  # on_event-style, after the tick
        ex._begin_record()  # the engine starts the next record before applying it

        ex.process_tick(2.0)

        assert fills == [D("1"), D("1")]

    def test_limit_matched_by_trade_is_skipped_by_tick_in_same_record(self):
        ex, fills = _exchange()
        ex._matching_engine = _BothHooksEngine()
        ex.buy(PAIR, D("3"), OrderType.LIMIT, price=D("101"))

        ex.process_trade(PAIR, D("101"), D("5"), TradeType.SELL, timestamp=1.0)
        ex.process_tick(1.0)

        assert fills == [D("1")]

    def test_limit_fills_once_per_record_over_several_records(self):
        ex, fills = _exchange()
        ex._matching_engine = _BothHooksEngine()
        ex.buy(PAIR, D("3"), OrderType.LIMIT, price=D("101"))

        for ts in (1.0, 2.0):
            ex.process_trade(PAIR, D("101"), D("5"), TradeType.SELL, timestamp=ts)
            ex.process_tick(ts)

        assert fills == [D("1"), D("1")]


class _DuplicateTradeEngine(MatchingEngine):
    """match_trade returns two partial results for the same order (and one oversized)."""

    def __init__(self, amounts: list[str]) -> None:
        self._amounts = amounts

    def check_and_match(self, order, order_book):
        return None

    def match_trade(self, trading_pair, price, amount, aggressor_side, orders):
        return [
            (o, MatchResult(fill_price=price, fill_amount=D(a), is_partial=True))
            for o in orders
            for a in self._amounts
        ]


class _BookGatedEngine(MatchingEngine):
    """Fills 1 BTC at the best ask; no fill when the ask side is empty."""

    def check_and_match(self, order, order_book):
        if order_book.best_ask is None or order.remaining_amount <= 0:
            return None
        return MatchResult(fill_price=D("101"), fill_amount=D("1"), is_partial=True)


class _RaiseOnceEngine(_OnePerMatchEngine):
    def __init__(self) -> None:
        self.armed = True

    def check_and_match(self, order, order_book):
        if self.armed:
            self.armed = False
            raise RuntimeError("boom")
        return super().check_and_match(order, order_book)


class TestRecordEpoch:
    def test_duplicate_trade_results_apply_once_per_record(self):  # M1
        ex, fills = _exchange()
        ex._matching_engine = _DuplicateTradeEngine(["2", "2"])
        ex.buy(PAIR, D("3"), OrderType.LIMIT, price=D("101"))

        ex.process_trade(PAIR, D("101"), D("5"), TradeType.SELL, timestamp=1.0)

        assert fills == [D("2")]

    def test_fill_is_capped_by_remaining_quantity(self):  # M1
        ex, fills = _exchange()
        ex._matching_engine = _DuplicateTradeEngine(["5"])
        ex.buy(PAIR, D("3"), OrderType.LIMIT, price=D("101"))

        ex.process_trade(PAIR, D("101"), D("5"), TradeType.SELL, timestamp=1.0)

        assert fills == [D("3")]

    def test_market_placed_on_empty_book_fills_on_first_liquid_record(self):  # M2
        ex, fills = _exchange()
        ex._matching_engine = _BookGatedEngine()
        book = ex.get_order_book(PAIR)
        book.apply_snapshot(bids=[], asks=[])
        ex.buy(PAIR, D("3"), OrderType.MARKET, price=D("101"))
        assert fills == []
        book.apply_snapshot(bids=[(D("100"), D("50"))], asks=[(D("101"), D("50"))])

        ex.process_tick(1.0)

        assert fills == [D("1")]

    def test_partial_market_placed_after_tick_fills_on_next_record(self):  # M3
        ex, fills = _exchange()
        ex._begin_record()
        ex.process_tick(1.0)  # this exchange already ticked for record N
        ex.buy(PAIR, D("3"), OrderType.MARKET, price=D("101"))  # a listener on another connector
        ex._begin_record()  # record N+1 starts

        ex.process_tick(2.0)

        assert fills == [D("1"), D("1")]

    def test_later_record_in_batch_still_matches_after_trade_fill(self):  # M4
        ex, fills = _exchange()
        ex._matching_engine = _BothHooksEngine()
        ex.buy(PAIR, D("3"), OrderType.LIMIT, price=D("101"))
        ex._begin_record()
        ex.process_trade(PAIR, D("101"), D("5"), TradeType.SELL, timestamp=1.0)
        ex._begin_record()  # a later liquid snapshot of the same run() batch

        ex.process_tick(2.0)

        assert fills == [D("1"), D("1")]

    def test_exception_in_record_does_not_suppress_next_record_fill(self):  # L1
        ex, fills = _exchange()
        ex._matching_engine = _RaiseOnceEngine()
        ex.buy(PAIR, D("1"), OrderType.LIMIT, price=D("101"))
        ex._begin_record()
        with contextlib.suppress(RuntimeError):
            ex.process_tick(1.0)
        ex._begin_record()

        ex.process_tick(2.0)

        assert fills == [D("1")]


class TestFillEpochBookkeeping:
    def test_cleanup_done_orders_drops_fill_epoch_entry(self):  # C
        ex, _ = _exchange()
        order_id = ex.buy(PAIR, D("1"), OrderType.MARKET, price=D("101"))
        assert order_id in ex._last_fill_epoch

        assert ex.order_tracker.cleanup_done_orders() == 1

        assert order_id not in ex._last_fill_epoch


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
