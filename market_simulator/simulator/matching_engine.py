"""Matching engines for order fill simulation.

Pluggable strategies for determining when and at what price orders fill.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import override

from market_simulator.core.exact import ArithOp, exact_eval
from market_simulator.core.types import InFlightOrder, MatchResult, OrderType, TradeType
from market_simulator.simulator.order_book import SimulatedOrderBook


def _walk_levels(
    levels: Iterable[tuple[Decimal, Decimal]],
    remaining: Decimal,
    price_ok: Callable[[Decimal], bool] | None = None,
) -> tuple[Decimal, Decimal, list[tuple[Decimal, Decimal]], Decimal]:
    """Walk depth levels, summing quantity and cost exactly.

    Products and sums use operand-sized exact contexts (see ``core.exact``), so a
    consumed level is never rounded away and float-derived depth never aborts the
    walk. Callers round the final VWAP in their own context.
    Returns ``(filled_amount, total_cost, consumed, remaining)``.
    """
    level_list = list(levels)

    def walk(
        add: ArithOp, sub: ArithOp, mul: ArithOp
    ) -> tuple[Decimal, Decimal, list[tuple[Decimal, Decimal]], Decimal]:
        left = remaining
        filled_amount = Decimal("0")
        total_cost = Decimal("0")
        consumed: list[tuple[Decimal, Decimal]] = []
        for price, qty in level_list:
            if price_ok is not None and not price_ok(price):
                break
            fill = min(left, qty)
            total_cost = add(total_cost, mul(fill, price))
            filled_amount = add(filled_amount, fill)
            left = sub(left, fill)
            consumed.append((price, fill))
            if left <= 0:
                break
        return filled_amount, total_cost, consumed, left

    # Ordinary decimal depth is exact in the ambient context (fast path); anything
    # that would round is recomputed with operand-sized exact operators.
    return exact_eval(walk)


class MatchingEngine(ABC):
    """Base class for order matching strategies."""

    @abstractmethod
    def check_and_match(
        self,
        order: InFlightOrder,
        order_book: SimulatedOrderBook,
    ) -> MatchResult | None:
        """Check if an order can be matched and return the result.

        Returns None if the order cannot be matched at this time.
        """
        ...

    def on_order_placed(self, order: InFlightOrder) -> None:  # noqa: B027
        """Hook called by the exchange once an order is open. Default: no-op."""

    def match_trade(  # noqa: B027
        self,
        trading_pair: str,
        price: Decimal,
        amount: Decimal,
        aggressor_side: TradeType | None,
        orders: Iterable[InFlightOrder],
    ) -> list[tuple[InFlightOrder, MatchResult]]:
        """Hook delivering a tape trade. Default: no fills (trades are ignored)."""
        return []


class ImmediateFillEngine(MatchingEngine):
    """Fills all orders immediately at the best available price.

    Use for: Unit tests where fill timing doesn't matter.
    - MARKET orders fill at best bid/ask.
    - LIMIT orders fill at limit price (assumes market is at that level).
    - Always fills the full amount.
    """

    @override
    def check_and_match(
        self,
        order: InFlightOrder,
        order_book: SimulatedOrderBook,
    ) -> MatchResult | None:
        if order.order_type == OrderType.MARKET:
            if order.trade_type == TradeType.BUY:
                price = order_book.best_ask
            else:
                price = order_book.best_bid
            if price is None:
                return None
        else:
            # LIMIT/LIMIT_MAKER: fill at limit price
            price = order.price

        return MatchResult(
            fill_price=price,
            fill_amount=order.remaining_amount,
            is_partial=False,
        )


class LimitOrderEngine(MatchingEngine):
    """Fills limit orders when market price crosses the limit level.

    Use for: Standard backtesting with realistic limit order behavior.
    - MARKET orders fill immediately at best price.
    - LIMIT BUY fills when best_ask <= limit price.
    - LIMIT SELL fills when best_bid >= limit price.
    - LIMIT_MAKER orders fill only when they would be maker (not crossing spread).
    """

    @override
    def check_and_match(
        self,
        order: InFlightOrder,
        order_book: SimulatedOrderBook,
    ) -> MatchResult | None:
        if order.order_type == OrderType.MARKET:
            return self._match_market(order, order_book)
        elif order.order_type == OrderType.LIMIT:
            return self._match_limit(order, order_book)
        elif order.order_type == OrderType.LIMIT_MAKER:
            return self._match_limit_maker(order, order_book)
        return None

    def _match_market(
        self, order: InFlightOrder, order_book: SimulatedOrderBook
    ) -> MatchResult | None:
        price = order_book.best_ask if order.trade_type == TradeType.BUY else order_book.best_bid
        if price is None:
            return None
        return MatchResult(
            fill_price=price,
            fill_amount=order.remaining_amount,
        )

    def _match_limit(
        self, order: InFlightOrder, order_book: SimulatedOrderBook
    ) -> MatchResult | None:
        if order.trade_type == TradeType.BUY:
            best_ask = order_book.best_ask
            if best_ask is None or best_ask > order.price:
                return None
            # Fill at limit price (price improvement in simulation)
            fill_price = order.price
        else:
            best_bid = order_book.best_bid
            if best_bid is None or best_bid < order.price:
                return None
            fill_price = order.price
        return MatchResult(
            fill_price=fill_price,
            fill_amount=order.remaining_amount,
        )

    def _match_limit_maker(
        self, order: InFlightOrder, order_book: SimulatedOrderBook
    ) -> MatchResult | None:
        """Maker-only: rejects if it would immediately cross the spread."""
        if order.trade_type == TradeType.BUY:
            best_ask = order_book.best_ask
            if best_ask is not None and order.price >= best_ask:
                return None  # Would be taker — reject
            # Wait for ask to come down to our level
            if best_ask is not None and best_ask <= order.price:
                return MatchResult(
                    fill_price=order.price,
                    fill_amount=order.remaining_amount,
                )
            return None
        else:
            best_bid = order_book.best_bid
            if best_bid is not None and order.price <= best_bid:
                return None  # Would be taker — reject
            if best_bid is not None and best_bid >= order.price:
                return MatchResult(
                    fill_price=order.price,
                    fill_amount=order.remaining_amount,
                )
            return None


class TradeThroughFillEngine(MatchingEngine):
    """Fills resting limit orders only when tape trades trade through them.

    Use for: Replay backtests driven by a trade tape, where book touch is not
    evidence of a fill.
    - MARKET orders keep the default behaviour (best bid/ask, as LimitOrderEngine).
    - LIMIT / LIMIT_MAKER orders never fill in ``check_and_match`` (no book
      touch / cross fills); they fill only via ``match_trade``.
    - A SELL-aggressor trade at price strictly below our bid fills the bid;
      a BUY-aggressor trade at price strictly above our ask fills the ask.
      A trade exactly at our price does NOT fill (no fill on touch).
    - Fill price is our limit price; fill qty is min(order remaining, trade
      qty still unconsumed). One trade is consumed across eligible orders in
      price priority (best price for the aggressor first), then FIFO.
    - No look-ahead: ``match_trade`` only considers orders that are open when
      the trade is delivered, so a trade processed before an order existed can
      never fill it. ``_placed_seq`` (placement order) is only the FIFO
      tiebreak; entries for filled/cancelled orders are pruned lazily.
    - Trades without an aggressor side (``None``) are skipped, never filled,
      and counted in ``skipped_no_side``.
    """

    def __init__(self) -> None:
        self._seq = 0
        # Keyed by order object identity (client order IDs are exchange-local, so
        # one engine shared across exchanges could collide). The order is kept in
        # the value so its id() cannot be recycled while the entry lives.
        self._placed_seq: dict[int, tuple[int, InFlightOrder]] = {}
        self.skipped_no_side = 0
        self._market_engine = LimitOrderEngine()

    @override
    def check_and_match(
        self,
        order: InFlightOrder,
        order_book: SimulatedOrderBook,
    ) -> MatchResult | None:
        if order.order_type == OrderType.MARKET:
            return self._market_engine.check_and_match(order, order_book)
        return None

    @override
    def on_order_placed(self, order: InFlightOrder) -> None:
        if order.order_type in (OrderType.LIMIT, OrderType.LIMIT_MAKER):
            self._seq += 1
            self._placed_seq[id(order)] = (self._seq, order)

    @override
    def match_trade(
        self,
        trading_pair: str,
        price: Decimal,
        amount: Decimal,
        aggressor_side: TradeType | None,
        orders: Iterable[InFlightOrder],
    ) -> list[tuple[InFlightOrder, MatchResult]]:
        open_orders = list(orders)
        # Lazily drop bookkeeping for orders that are filled or cancelled.
        # Pruning is per entry (order state), so other exchanges' orders survive.
        for stale in [k for k, (_, o) in self._placed_seq.items() if not o.is_open]:
            del self._placed_seq[stale]
        if aggressor_side is None:
            self.skipped_no_side += 1
            return []

        # SELL aggressor hits our bids priced above the trade; BUY lifts asks below it.
        victim = TradeType.BUY if aggressor_side == TradeType.SELL else TradeType.SELL
        eligible = [
            o
            for o in open_orders
            if o.trading_pair == trading_pair
            and o.trade_type == victim
            and id(o) in self._placed_seq
            and (o.price > price if victim == TradeType.BUY else o.price < price)
        ]
        # Best price for the aggressor first (highest bid / lowest ask), then FIFO.
        sign = -1 if victim == TradeType.BUY else 1
        eligible.sort(key=lambda o: (sign * o.price, self._placed_seq[id(o)][0]))

        results: list[tuple[InFlightOrder, MatchResult]] = []
        left = amount
        for order in eligible:
            if left <= 0:
                break
            qty = min(order.remaining_amount, left)
            if qty <= 0:
                continue
            left -= qty
            results.append(
                (
                    order,
                    MatchResult(
                        fill_price=order.price,
                        fill_amount=qty,
                        is_partial=qty < order.remaining_amount,
                    ),
                )
            )
        return results


class OrderBookDepthEngine(MatchingEngine):
    """Fills by walking order book depth for realistic slippage.

    Use for: High-fidelity simulation where order size vs liquidity matters.
    - Uses VWAP across order book levels.
    - Partial fills if insufficient liquidity.
    """

    @override
    def check_and_match(
        self,
        order: InFlightOrder,
        order_book: SimulatedOrderBook,
    ) -> MatchResult | None:
        if order.order_type == OrderType.MARKET:
            return self._match_with_depth(order, order_book)
        elif order.order_type == OrderType.LIMIT:
            return self._match_limit_with_depth(order, order_book)
        elif order.order_type == OrderType.LIMIT_MAKER:
            # Maker orders don't walk depth — they sit in the book
            return self._match_maker_passive(order, order_book)
        return None

    def _match_with_depth(
        self, order: InFlightOrder, order_book: SimulatedOrderBook
    ) -> MatchResult | None:
        """Walk depth for market orders."""
        side = order.trade_type
        remaining = order.remaining_amount
        levels = (
            order_book.get_depth(TradeType.SELL, levels=100)
            if side == TradeType.BUY
            else order_book.get_depth(TradeType.BUY, levels=100)
        )

        filled_amount, total_cost, consumed, remaining = _walk_levels(levels, remaining)

        if filled_amount <= 0:
            return None

        vwap = total_cost / filled_amount
        return MatchResult(
            fill_price=vwap,
            fill_amount=filled_amount,
            is_partial=remaining > 0,
            consumed_levels=tuple(consumed),
        )

    def _match_limit_with_depth(
        self, order: InFlightOrder, order_book: SimulatedOrderBook
    ) -> MatchResult | None:
        """Walk depth for limit orders, respecting the price limit."""
        if order.trade_type == TradeType.BUY:
            best_ask = order_book.best_ask
            if best_ask is None or best_ask > order.price:
                return None
            levels = order_book.get_depth(TradeType.SELL, levels=100)
            price_ok = lambda p: p <= order.price  # noqa: E731
        else:
            best_bid = order_book.best_bid
            if best_bid is None or best_bid < order.price:
                return None
            levels = order_book.get_depth(TradeType.BUY, levels=100)
            price_ok = lambda p: p >= order.price  # noqa: E731

        filled_amount, total_cost, consumed, remaining = _walk_levels(
            levels, order.remaining_amount, price_ok
        )

        if filled_amount <= 0:
            return None

        vwap = total_cost / filled_amount
        return MatchResult(
            fill_price=vwap,
            fill_amount=filled_amount,
            is_partial=remaining > 0,
            consumed_levels=tuple(consumed),
        )

    def _match_maker_passive(
        self, order: InFlightOrder, order_book: SimulatedOrderBook
    ) -> MatchResult | None:
        """Passive fill: only fills if price comes to us."""
        if order.trade_type == TradeType.BUY:
            best_ask = order_book.best_ask
            if best_ask is None or best_ask > order.price:
                return None
            # Price came to us — fill at our limit
            return MatchResult(
                fill_price=order.price,
                fill_amount=order.remaining_amount,
            )
        else:
            best_bid = order_book.best_bid
            if best_bid is None or best_bid < order.price:
                return None
            return MatchResult(
                fill_price=order.price,
                fill_amount=order.remaining_amount,
            )
