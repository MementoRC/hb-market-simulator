"""SimulatedExchange: the central component that coordinates order management,
matching, balance tracking, and event emission.

This is the pure-Python simulation engine. It has no hummingbot imports.
The hb_compat layer wraps it as a ConnectorBase-compatible object.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from enum import Enum
from typing import Any

from market_simulator.core.events import MarketEvent, SimulatorEvent
from market_simulator.core.types import (
    InFlightOrder,
    OrderStatus,
    OrderType,
    PositionAction,
    PriceType,
    TradeFee,
    TradeType,
    TradingRule,
)
from market_simulator.hb_compat.event_bus_adapter import EventBusAdapter
from market_simulator.simulator.balance_manager import BalanceManager
from market_simulator.simulator.fee_model import FeeModel, FlatFeeModel
from market_simulator.simulator.matching_engine import LimitOrderEngine, MatchingEngine
from market_simulator.simulator.order_book import SimulatedOrderBook
from market_simulator.simulator.order_tracker import OrderTracker
from market_simulator.simulator.trigger_engine import (
    StandardTriggerEngine,
    TriggerEngine,
)

logger = logging.getLogger(__name__)

_EXACT_PRECISION = 120


def _trim_levels(
    levels: tuple[tuple[Decimal, Decimal], ...],
    fill_amount: Decimal,
    fill_price: Decimal,
) -> tuple[tuple[tuple[Decimal, Decimal], ...], Decimal]:
    """Trim a depth breakdown to the applied fill qty, in walk order (best price first).

    Full levels are kept until the quantity is used up, then one partial level, then
    nothing. If the breakdown exceeded ``fill_amount`` (the fill was capped), the price
    becomes the VWAP of the trimmed levels; otherwise ``fill_price`` is returned as is.
    """
    kept: list[tuple[Decimal, Decimal]] = []
    with localcontext() as ctx:
        ctx.prec = _EXACT_PRECISION
        remaining = fill_amount
        total = Decimal("0")
        cost = Decimal("0")
        for price, qty in levels:
            total += qty
            take = min(qty, remaining)
            if take > 0:
                kept.append((price, take))
                cost += price * take
                remaining -= take
        capped = total > fill_amount
    if capped and kept:
        fill_price = cost / (fill_amount - remaining)
    return tuple(kept), fill_price


@dataclass
class _FillPlan:
    """Every precomputed value of a fill; committing it is assignment only."""

    fill_price: Decimal
    fill_amount: Decimal
    fee: TradeFee
    fee_currency: str
    now: float
    balance_plan: dict[str, tuple[Decimal, Decimal]]
    order_plan: tuple[Decimal, Decimal, Decimal, OrderStatus]
    order_book: SimulatedOrderBook | None
    book_plan: dict[Decimal, Decimal] | None
    completed_quote_amount: Decimal | None


# ---------------------------------------------------------------------------
# Event payload dataclasses (mirrors hummingbot event classes)
# ---------------------------------------------------------------------------


@dataclass
class OrderCreatedEvent:
    timestamp: float
    order_id: str
    trading_pair: str
    order_type: OrderType
    trade_type: TradeType
    amount: Decimal
    price: Decimal


@dataclass
class OrderFilledEvent:
    timestamp: float
    order_id: str
    trading_pair: str
    trade_type: TradeType
    order_type: OrderType
    fill_price: Decimal
    fill_amount: Decimal
    trade_fee: TradeFee
    exchange_trade_id: str = ""


@dataclass
class OrderCompletedEvent:
    timestamp: float
    order_id: str
    trading_pair: str
    order_type: OrderType
    trade_type: TradeType
    base_amount: Decimal
    quote_amount: Decimal
    fee_amount: Decimal
    fee_currency: str


@dataclass
class OrderCancelledEvent:
    timestamp: float
    order_id: str
    trading_pair: str


@dataclass
class OrderFailureEvent:
    timestamp: float
    order_id: str
    order_type: OrderType


@dataclass
class OrderTriggeredEvent:
    timestamp: float
    original_order_id: str
    trading_pair: str
    order_type: OrderType
    trade_type: TradeType
    trigger_price: Decimal | None


# ---------------------------------------------------------------------------
# Exchange configuration
# ---------------------------------------------------------------------------


@dataclass
class SimulatedExchangeConfig:
    name: str = "simulated_exchange"
    trading_pairs: list[str] = field(default_factory=list)
    trading_rules: dict[str, TradingRule] = field(default_factory=dict)
    initial_balances: dict[str, Decimal] = field(default_factory=dict)
    is_perpetual: bool = False


# ---------------------------------------------------------------------------
# SimulatedExchange
# ---------------------------------------------------------------------------


class SimulatedExchange:
    """Pure-Python simulated exchange.

    Coordinates:
      - SimulatedOrderBook (per trading pair)
      - BalanceManager (collateral locking)
      - MatchingEngine (pluggable fill strategy)
      - OrderTracker (in-flight order management)
      - FeeModel (trade cost calculation)
      - EventBus (event emission)
    """

    def __init__(
        self,
        config: SimulatedExchangeConfig | None = None,
        matching_engine: MatchingEngine | None = None,
        fee_model: FeeModel | None = None,
        trigger_engine: TriggerEngine | None = None,
    ) -> None:
        self._config = config or SimulatedExchangeConfig()
        self._name = self._config.name
        self._trading_pairs = list(self._config.trading_pairs)

        # Components
        self._order_books: dict[str, SimulatedOrderBook] = {}
        self._balance_manager = BalanceManager()
        self._matching_engine = matching_engine or LimitOrderEngine()
        self._order_tracker = OrderTracker()
        self._order_tracker._on_remove = self._forget_fill_epoch  # noqa: SLF001
        self._fee_model = fee_model or FlatFeeModel()
        self._event_bus = EventBusAdapter()
        self._trigger_engine: TriggerEngine = trigger_engine or StandardTriggerEngine()

        # Trading rules
        self._trading_rules: dict[str, TradingRule] = dict(self._config.trading_rules)

        # State
        self._current_timestamp: float = 0.0
        # Record epoch: an order that actually filled in the current epoch (at placement,
        # via process_trade or process_tick) is not matched again until the epoch advances.
        # The engine advances it via _begin_record() when a record starts being applied; a
        # standalone exchange (no engine) advances it when process_tick finishes.
        self._record_epoch = 0
        self._last_fill_epoch: dict[str, int] = {}
        self._record_managed = False
        self._trade_epoch = -1
        self._ready = False
        self._trade_counter = 0

        # Initialize
        self._initialize()

    def _initialize(self) -> None:
        """Set up order books and balances from config."""
        for pair in self._trading_pairs:
            self._order_books[pair] = SimulatedOrderBook(pair)
            if pair not in self._trading_rules:
                self._trading_rules[pair] = TradingRule(trading_pair=pair)

        if self._config.initial_balances:
            self._balance_manager.set_initial_balances(self._config.initial_balances)

    # -------------------------------------------------------------------
    # Properties
    # -------------------------------------------------------------------

    @property
    def name(self) -> str:
        return self._name

    @property
    def trading_pairs(self) -> list[str]:
        return self._trading_pairs

    @property
    def ready(self) -> bool:
        return self._ready

    @ready.setter
    def ready(self, value: bool) -> None:
        self._ready = value

    @property
    def trading_rules(self) -> dict[str, TradingRule]:
        return self._trading_rules

    @property
    def in_flight_orders(self) -> dict[str, InFlightOrder]:
        return self._order_tracker.in_flight_orders

    @property
    def event_bus(self) -> EventBusAdapter:
        return self._event_bus

    @property
    def balance_manager(self) -> BalanceManager:
        return self._balance_manager

    @property
    def order_tracker(self) -> OrderTracker:
        return self._order_tracker

    @property
    def current_timestamp(self) -> float:
        return self._current_timestamp

    # -------------------------------------------------------------------
    # Market data
    # -------------------------------------------------------------------

    def get_order_book(self, trading_pair: str) -> SimulatedOrderBook:
        if trading_pair not in self._order_books:
            raise ValueError(f"Unknown trading pair: {trading_pair}")
        return self._order_books[trading_pair]

    def get_price_by_type(self, trading_pair: str, price_type: PriceType) -> Decimal:
        return self.get_order_book(trading_pair).get_price_by_type(price_type)

    def quantize_order_price(self, trading_pair: str, price: Decimal) -> Decimal:
        rule = self._trading_rules.get(trading_pair)
        if rule:
            return rule.quantize_order_price(price)
        return price

    def quantize_order_amount(self, trading_pair: str, amount: Decimal) -> Decimal:
        rule = self._trading_rules.get(trading_pair)
        if rule:
            return rule.quantize_order_amount(amount)
        return amount

    # -------------------------------------------------------------------
    # Balance
    # -------------------------------------------------------------------

    def get_balance(self, currency: str) -> Decimal:
        return self._balance_manager.get_balance(currency)

    def get_available_balance(self, currency: str) -> Decimal:
        return self._balance_manager.get_available_balance(currency)

    def get_all_balances(self) -> dict[str, Decimal]:
        return self._balance_manager.get_all_balances()

    def set_initial_balances(self, balances: dict[str, Decimal]) -> None:
        self._balance_manager.set_initial_balances(balances)

    # -------------------------------------------------------------------
    # Event delegation
    # -------------------------------------------------------------------

    def add_listener(self, event_tag: Enum | int, listener: Callable) -> None:
        self._event_bus.add_listener(event_tag, listener)

    def remove_listener(self, event_tag: Enum | int, listener: Callable) -> None:
        self._event_bus.remove_listener(event_tag, listener)

    def trigger_event(self, event_tag: Enum | int, message: Any) -> None:
        self._event_bus.trigger_event(event_tag, message)

    # -------------------------------------------------------------------
    # Order placement
    # -------------------------------------------------------------------

    def buy(
        self,
        trading_pair: str,
        amount: Decimal,
        order_type: OrderType,
        price: Decimal,
        position_action: PositionAction = PositionAction.NIL,
        trigger_price: Decimal | None = None,
        trail_amount: Decimal | None = None,
        **kwargs: Any,
    ) -> str:
        return self._place_order(
            trading_pair,
            TradeType.BUY,
            order_type,
            amount,
            price,
            position_action,
            trigger_price=trigger_price,
            trail_amount=trail_amount,
        )

    def sell(
        self,
        trading_pair: str,
        amount: Decimal,
        order_type: OrderType,
        price: Decimal,
        position_action: PositionAction = PositionAction.NIL,
        trigger_price: Decimal | None = None,
        trail_amount: Decimal | None = None,
        **kwargs: Any,
    ) -> str:
        return self._place_order(
            trading_pair,
            TradeType.SELL,
            order_type,
            amount,
            price,
            position_action,
            trigger_price=trigger_price,
            trail_amount=trail_amount,
        )

    def cancel(self, trading_pair: str, client_order_id: str) -> None:
        """Cancel an open order."""
        order = self._order_tracker.cancel_order(client_order_id, timestamp=self._current_timestamp)
        if order is None:
            logger.warning("Cannot cancel order %s: not found or already done", client_order_id)
            return

        # Release locked collateral.
        # For conditional BUY orders the collateral was locked at trigger_price,
        # so we must release the same amount.
        if order.trade_type == TradeType.BUY:
            locked_currency = order.quote_asset
            collateral_price = (
                order.trigger_price
                if (order.order_type.is_conditional_type() and order.trigger_price is not None)
                else order.price
            )
            locked_amount = order.remaining_amount * collateral_price
        else:
            locked_currency = order.base_asset
            locked_amount = order.remaining_amount

        self._balance_manager.apply_cancel(locked_currency, locked_amount)

        # Clean up any trailing stop reference for cancelled conditional orders.
        if order.order_type.is_conditional_type() and isinstance(
            self._trigger_engine, StandardTriggerEngine
        ):
            self._trigger_engine.clear_trailing_reference(client_order_id)

        self._event_bus.trigger_event(
            MarketEvent.OrderCancelled,
            OrderCancelledEvent(
                timestamp=self._current_timestamp,
                order_id=client_order_id,
                trading_pair=trading_pair,
            ),
        )

    def get_in_flight_order(self, client_order_id: str) -> InFlightOrder | None:
        return self._order_tracker.get_order(client_order_id)

    # -------------------------------------------------------------------
    # Tick processing
    # -------------------------------------------------------------------

    def process_tick(self, timestamp: float) -> None:
        """Advance the exchange to the given timestamp.

        Processing order:
        1. Update current timestamp.
        2. Evaluate all open conditional orders via TriggerEngine; fire any
           that have met their trigger condition (cancel + spawn market order).
        3. Match remaining open non-conditional orders via the MatchingEngine.

        An order matches at most once per record: a MARKET order matched at placement (before
        this tick, or as a fired conditional's child in step 2) or an order matched by
        ``process_trade`` for this record is skipped in step 3, and its unfilled remainder
        waits for the next record. Without an engine driving records (``_begin_record``), a
        tick closes the record: the epoch advances when it finishes, even if it raised.
        """
        try:
            self._process_tick(timestamp)
        finally:
            if not self._record_managed:
                self._record_epoch += 1

    def _begin_record(self) -> None:
        """Start a new record epoch (engine hook, called before the record is applied)."""
        self._record_managed = True
        self._record_epoch += 1

    def _end_record_management(self) -> None:
        """Return to standalone epoch handling (engine hook, called when a replay ends)."""
        self._record_managed = False

    def _forget_fill_epoch(self, client_order_id: str) -> None:
        self._last_fill_epoch.pop(client_order_id, None)

    def _filled_this_record(self, order: InFlightOrder) -> bool:
        return self._last_fill_epoch.get(order.client_order_id) == self._record_epoch

    def _process_tick(self, timestamp: float) -> None:
        self._current_timestamp = timestamp

        # Step 2: Evaluate conditional orders.
        # Snapshot the list to avoid mutation issues while iterating.
        for order in list(self._order_tracker.conditional_orders):
            order_book = self._order_books.get(order.trading_pair)
            if order_book is None:
                continue

            snapshot = self._build_order_book_snapshot(order_book)
            if self._trigger_engine.evaluate(order, snapshot, timestamp):
                self._fire_conditional_order(order, timestamp)

        # Step 3: Match non-conditional open orders.
        for order in list(self._order_tracker.non_conditional_orders):
            if self._filled_this_record(order):
                continue
            order_book = self._order_books.get(order.trading_pair)
            if order_book is None:
                continue

            result = self._matching_engine.check_and_match(order, order_book)
            if result is None:
                continue

            self._process_fill(
                order,
                result.fill_price,
                result.fill_amount,
                consumed_levels=getattr(result, "consumed_levels", None),
            )

    def process_trade(
        self,
        trading_pair: str,
        price: Decimal,
        amount: Decimal,
        aggressor_side: TradeType | None,
        timestamp: float | None = None,
    ) -> None:
        """Deliver a tape trade to the matching engine and apply resulting fills.

        Fills are stamped with ``timestamp`` (the tape event time) when given,
        else the exchange's current timestamp. The tape trade is already applied
        to the order book by the caller, so fills here do not consume book depth.
        Engines that do not consume trades (default hook) produce no fills.
        """
        if not self._record_managed:
            # Standalone: a second trade without an intervening tick is a new record.
            if self._trade_epoch == self._record_epoch:
                self._record_epoch += 1
            self._trade_epoch = self._record_epoch
        orders = list(self._order_tracker.non_conditional_orders)
        for order, result in self._matching_engine.match_trade(
            trading_pair, price, amount, aggressor_side, orders
        ):
            # Cancelled/closed since the snapshot, or already filled in this record (an engine
            # may return several partial results for one order from a single trade).
            if not order.is_open or self._filled_this_record(order):
                continue
            self._process_fill(
                order,
                result.fill_price,
                result.fill_amount,
                timestamp=timestamp,
                apply_to_book=False,
                is_maker=True,
            )

    # -------------------------------------------------------------------
    # Internal methods
    # -------------------------------------------------------------------

    def _place_order(
        self,
        trading_pair: str,
        trade_type: TradeType,
        order_type: OrderType,
        amount: Decimal,
        price: Decimal,
        position_action: PositionAction = PositionAction.NIL,
        trigger_price: Decimal | None = None,
        trail_amount: Decimal | None = None,
        lead_events: list[tuple[Any, Any]] | None = None,
    ) -> str:
        """Internal order placement with validation, collateral locking, and events.

        ``lead_events`` are emitted just before this order's own first event, once the
        placement can no longer be rolled back (used by conditional triggering).
        """
        # Quantize
        rule = self._trading_rules.get(trading_pair)
        if rule:
            amount = rule.quantize_order_amount(amount)
            if order_type != OrderType.MARKET:
                price = rule.quantize_order_price(price)
            if trigger_price is not None:
                trigger_price = rule.quantize_order_price(trigger_price)

        # Create tracked order
        order = self._order_tracker.create_order(
            trading_pair=trading_pair,
            order_type=order_type,
            trade_type=trade_type,
            amount=amount,
            price=price,
            timestamp=self._current_timestamp,
            position_action=position_action,
            trigger_price=trigger_price,
            trail_amount=trail_amount,
        )

        # Lock collateral.
        # For conditional BUY orders, lock at trigger_price * amount when a
        # trigger_price is set (worst-case execution price); otherwise fall back
        # to the order price.  SELL orders always lock the base amount.
        if trade_type == TradeType.BUY:
            lock_currency = trading_pair.split("-")[1]
            collateral_price = (
                trigger_price
                if (order_type.is_conditional_type() and trigger_price is not None)
                else price
            )
            lock_amount = amount * collateral_price
        else:
            lock_currency = trading_pair.split("-")[0]
            lock_amount = amount

        locked_before = self._balance_manager.get_locked(lock_currency)
        plan: _FillPlan | None = None
        try:
            if not self._balance_manager.lock_collateral(lock_currency, lock_amount):
                self._order_tracker.fail_order(
                    order.client_order_id, timestamp=self._current_timestamp
                )
                self._emit_deferred(lead_events)
                self._event_bus.trigger_event(
                    MarketEvent.OrderFailure,
                    OrderFailureEvent(
                        timestamp=self._current_timestamp,
                        order_id=order.client_order_id,
                        order_type=order_type,
                    ),
                )
                return order.client_order_id

            # Transition to OPEN and register with the engine before the order becomes
            # observable to event listeners (so no trade can slip past registration).
            self._order_tracker.open_order(order.client_order_id, timestamp=self._current_timestamp)
            if not order.is_conditional:
                self._matching_engine.on_order_placed(order)

            # A market order matches immediately. The matcher and fee model are called
            # once; the whole fill is planned before any event is emitted, so a failure
            # can be rolled back with nothing externally visible having happened.
            if order_type == OrderType.MARKET:
                order_book = self._order_books.get(trading_pair)
                if order_book:
                    result = self._matching_engine.check_and_match(order, order_book)
                    if result:
                        plan = self._prepare_fill(
                            order,
                            result.fill_price,
                            result.fill_amount,
                            None,
                            True,
                            None,
                            getattr(result, "consumed_levels", None),
                        )
        except Exception:
            # Roll back: unregister the order and restore the collateral lock.
            order.status = OrderStatus.CANCELLED
            self._order_tracker.discard_order(order.client_order_id)
            self._balance_manager.restore_locked(lock_currency, locked_before)
            raise

        self._emit_deferred(lead_events)
        event_tag = (
            MarketEvent.BuyOrderCreated
            if trade_type == TradeType.BUY
            else MarketEvent.SellOrderCreated
        )
        self._event_bus.trigger_event(
            event_tag,
            OrderCreatedEvent(
                timestamp=self._current_timestamp,
                order_id=order.client_order_id,
                trading_pair=trading_pair,
                order_type=order_type,
                trade_type=trade_type,
                amount=amount,
                price=price,
            ),
        )

        if plan is not None:
            self._commit_fill(order, plan)

        return order.client_order_id

    def _emit_deferred(self, events: list[tuple[Any, Any]] | None) -> None:
        """Emit events a caller buffered until the placement could no longer be rolled back."""
        for tag, payload in events or ():
            self._event_bus.trigger_event(tag, payload)

    def _build_order_book_snapshot(
        self, order_book: SimulatedOrderBook
    ) -> dict[str, Decimal | None]:
        """Build a snapshot dict suitable for TriggerEngine.evaluate().

        :param order_book: The SimulatedOrderBook for the trading pair.
        :return: Dict with keys best_bid, best_ask, last_trade.
        """
        return {
            "best_bid": order_book.best_bid,
            "best_ask": order_book.best_ask,
            "last_trade": order_book.last_trade_price,
        }

    def _fire_conditional_order(self, order: InFlightOrder, timestamp: float) -> None:
        """Fire a triggered conditional order.

        Steps:
        1. Cancel the conditional order (updates status, releases collateral).
        2. Emit OrderTriggered event.
        3. Place a new MARKET order with the same trading_pair, amount, and
           trade_type — the new order gets a fresh order ID.

        :param order: The conditional order whose trigger condition is met.
        :param timestamp: Current simulation timestamp.
        """
        original_order_id = order.client_order_id
        trading_pair = order.trading_pair

        if not order.is_open:
            # Already gone (race condition or double evaluation) — skip.
            logger.warning(
                "Attempted to fire conditional order %s but it was no longer open",
                original_order_id,
            )
            return

        # Collateral locked for the conditional order (pure computation, before any mutation).
        if order.trade_type == TradeType.BUY:
            locked_currency = order.quote_asset
            collateral_price = (
                order.trigger_price
                if (order.order_type.is_conditional_type() and order.trigger_price is not None)
                else order.price
            )
            locked_amount = order.remaining_amount * collateral_price
        else:
            locked_currency = order.base_asset
            locked_amount = order.remaining_amount

        # Snapshot the parent so the whole trigger can be rolled back.
        prev_status = order.status
        prev_update_ts = order.last_update_timestamp
        locked_before = self._balance_manager.get_locked(locked_currency)

        # Step 1: Cancel the conditional order and release its locked collateral.
        # We do NOT emit OrderCancelled here — instead OrderTriggered is emitted, and
        # only once the child's placement can no longer be rolled back.
        try:
            self._order_tracker.cancel_order(original_order_id, timestamp=timestamp)
            self._balance_manager.apply_cancel(locked_currency, locked_amount)

            triggered = (
                SimulatorEvent.OrderTriggered,
                OrderTriggeredEvent(
                    timestamp=timestamp,
                    original_order_id=original_order_id,
                    trading_pair=trading_pair,
                    order_type=order.order_type,
                    trade_type=order.trade_type,
                    trigger_price=order.trigger_price,
                ),
            )

            # Steps 2+3: Place a new MARKET order for the same pair/amount/direction;
            # OrderTriggered is emitted just before the child's own first event.
            self._place_order(
                trading_pair,
                order.trade_type,
                OrderType.MARKET,
                order.amount,
                Decimal("0"),  # price unused for MARKET
                lead_events=[triggered],
            )
        except Exception:
            order.status = prev_status
            order.last_update_timestamp = prev_update_ts
            self._balance_manager.restore_locked(locked_currency, locked_before)
            raise

        # Clean up trailing reference if the trigger engine supports it.
        if isinstance(self._trigger_engine, StandardTriggerEngine):
            self._trigger_engine.clear_trailing_reference(original_order_id)

        logger.debug(
            "Fired conditional order %s (%s %s %s) → new MARKET order placed",
            original_order_id,
            order.order_type.name,
            order.trade_type.name,
            trading_pair,
        )

    def _process_fill(
        self,
        order: InFlightOrder,
        fill_price: Decimal,
        fill_amount: Decimal,
        timestamp: float | None = None,
        apply_to_book: bool = True,
        is_maker: bool | None = None,
        consumed_levels: tuple[tuple[Decimal, Decimal], ...] | None = None,
    ) -> None:
        """Process a fill: update balance, order state, emit events.

        ``consumed_levels`` (per-level price/qty from a depth walk) debits each
        level of the book separately; None falls back to a single debit at
        ``fill_price``.

        ``timestamp`` overrides the exchange clock for stamping (tape fills);
        ``apply_to_book=False`` skips consuming book liquidity (the tape trade
        was already applied to the book).
        ``is_maker`` (None = decide from order type) is forwarded to the fee
        model only when set, so custom FeeModels with the old signature work.
        """
        plan = self._prepare_fill(
            order,
            fill_price,
            fill_amount,
            timestamp,
            apply_to_book,
            is_maker,
            consumed_levels,
        )
        if plan is None:
            return
        self._commit_fill(order, plan)

    def _commit_fill(self, order: InFlightOrder, plan: _FillPlan) -> None:
        """Assign a prepared fill and emit its events (cannot raise before the last assignment)."""
        fill_price = plan.fill_price
        fill_amount = plan.fill_amount
        fee = plan.fee
        fee_currency = plan.fee_currency
        now = plan.now

        # Commit: pure assignments only (everything that can raise ran in _prepare_fill).
        self._last_fill_epoch[order.client_order_id] = self._record_epoch
        self._balance_manager.commit_fill(plan.balance_plan)
        order.commit_fill(plan.order_plan)
        order.last_update_timestamp = now

        # Apply trade to order book (consume liquidity) BEFORE emitting events, so a
        # listener that submits an order synchronously sees only the residual book.
        if plan.order_book is not None and plan.book_plan is not None:
            plan.order_book.commit_debits(plan.book_plan, order.trade_type, fill_price)

        # Generate trade ID
        self._trade_counter += 1
        trade_id = f"TRADE-{self._trade_counter:08d}"

        # Emit OrderFilled
        self._event_bus.trigger_event(
            MarketEvent.OrderFilled,
            OrderFilledEvent(
                timestamp=now,
                order_id=order.client_order_id,
                trading_pair=order.trading_pair,
                trade_type=order.trade_type,
                order_type=order.order_type,
                fill_price=fill_price,
                fill_amount=fill_amount,
                trade_fee=fee,
                exchange_trade_id=trade_id,
            ),
        )

        # If fully filled, emit OrderCompleted
        if order.status == OrderStatus.FILLED and plan.completed_quote_amount is not None:
            event_tag = (
                MarketEvent.BuyOrderCompleted
                if order.trade_type == TradeType.BUY
                else MarketEvent.SellOrderCompleted
            )
            self._event_bus.trigger_event(
                event_tag,
                OrderCompletedEvent(
                    timestamp=now,
                    order_id=order.client_order_id,
                    trading_pair=order.trading_pair,
                    order_type=order.order_type,
                    trade_type=order.trade_type,
                    base_amount=order.filled_amount,
                    quote_amount=plan.completed_quote_amount,
                    fee_amount=order.fee_paid,
                    fee_currency=fee_currency,
                ),
            )

    def _prepare_fill(
        self,
        order: InFlightOrder,
        fill_price: Decimal,
        fill_amount: Decimal,
        timestamp: float | None,
        apply_to_book: bool,
        is_maker: bool | None,
        consumed_levels: tuple[tuple[Decimal, Decimal], ...] | None,
    ) -> _FillPlan | None:
        """Compute every new value for a fill without mutating any state.

        Anything that can raise (fee model, decimal arithmetic under a trapping
        context, book-debit validation) runs here, so a failure leaves the order,
        balances and book untouched and no event is emitted.
        """
        fill_amount = min(fill_amount, order.remaining_amount)
        if fill_amount <= 0:
            return None
        if consumed_levels is not None:
            consumed_levels, fill_price = _trim_levels(consumed_levels, fill_amount, fill_price)
        now = self._current_timestamp if timestamp is None else timestamp
        # Calculate fee
        fee_kwargs = {} if is_maker is None else {"is_maker": is_maker}
        fee = self._fee_model.calculate_fee(
            order.trading_pair,
            order.trade_type,
            order.order_type,
            fill_amount,
            fill_price,
            **fee_kwargs,
        )
        fee_amount = fee.total_flat_fee
        fee_currency = order.quote_asset  # Default to quote

        if fee.flat_fees:
            fee_currency = fee.flat_fees[0][0]

        # Compute every book debit up front (pure): anything that can raise must do so
        # before any order/balance/book state is committed, so a failed fill is atomic.
        order_book = self._order_books.get(order.trading_pair)
        book_plan: dict[Decimal, Decimal] | None = None
        if order_book and apply_to_book:
            if consumed_levels is not None:
                # An explicit breakdown (even an empty one) is authoritative: debit exactly
                # those levels. An empty breakdown debits nothing, because falling back to a
                # single debit at fill_price could hit a level the matcher never consumed.
                # Last trade price is the reported (VWAP) fill price; levels stay untouched.
                book_plan = order_book.plan_debits(consumed_levels, order.trade_type)
            else:
                book_plan = order_book.plan_debits(((fill_price, fill_amount),), order.trade_type)

        balance_plan = self._balance_manager.plan_fill(
            base_currency=order.base_asset,
            quote_currency=order.quote_asset,
            amount=fill_amount,
            price=fill_price,
            fee_amount=fee_amount,
            fee_currency=fee_currency,
            is_buy=order.trade_type == TradeType.BUY,
        )
        order_plan = order.plan_fill(fill_price, fill_amount, fee_amount)
        # OrderCompleted payload value, computed now (only if this fill completes the
        # order) so no arithmetic runs after commit.
        completed_quote_amount = (
            order_plan[0] * order_plan[1] if order_plan[3] == OrderStatus.FILLED else None
        )
        return _FillPlan(
            fill_price=fill_price,
            fill_amount=fill_amount,
            fee=fee,
            fee_currency=fee_currency,
            now=now,
            balance_plan=balance_plan,
            order_plan=order_plan,
            order_book=order_book if (order_book and apply_to_book) else None,
            book_plan=book_plan,
            completed_quote_amount=completed_quote_amount,
        )
