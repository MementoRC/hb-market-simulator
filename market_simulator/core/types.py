"""Core data types for market simulation.

OrderType, TradeType, PriceType and PositionAction are the canonical enums
from hb-data-type-primitives, re-exported via the hb_compat layer (see
hb_compat/common.py — ADR 0001 Group D). OrderStatus, TradingRule, TradeFee
and InFlightOrder are deliberately simulator-specific: they have no DTP
equivalent, or a different shape (DTP's OrderState and TradeFeeBase hierarchy
differ); see hb-market-simulator issue #58 for the rationale.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum, auto

from market_simulator.hb_compat.common import OrderType, PositionAction, PriceType, TradeType

__all__ = [
    "InFlightOrder",
    "MatchResult",
    "OrderStatus",
    "OrderType",
    "PositionAction",
    "PriceType",
    "TradeFee",
    "TradeType",
    "TradingRule",
]

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class OrderStatus(Enum):
    PENDING_CREATE = auto()
    OPEN = auto()
    PARTIALLY_FILLED = auto()
    FILLED = auto()
    PENDING_CANCEL = auto()
    CANCELLED = auto()
    FAILED = auto()


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class TradingRule:
    """Trading constraints for a pair, mirroring hummingbot's TradingRule."""

    trading_pair: str
    min_order_size: Decimal = Decimal("0")
    max_order_size: Decimal = Decimal("1000000")
    min_price_increment: Decimal = Decimal("0.01")
    min_base_amount_increment: Decimal = Decimal("0.001")
    min_notional_size: Decimal = Decimal("0")
    min_quote_amount_increment: Decimal = Decimal("0.01")

    def quantize_order_amount(self, amount: Decimal) -> Decimal:
        """Quantize order amount to allowed increment."""
        if self.min_base_amount_increment <= 0:
            return amount
        return (amount // self.min_base_amount_increment) * self.min_base_amount_increment

    def quantize_order_price(self, price: Decimal) -> Decimal:
        """Quantize order price to allowed increment."""
        if self.min_price_increment <= 0:
            return price
        return (price // self.min_price_increment) * self.min_price_increment


@dataclass
class TradeFee:
    """Fee charged for a trade."""

    percent: Decimal = Decimal("0")
    flat_fees: list[tuple[str, Decimal]] = field(default_factory=list)

    @property
    def total_flat_fee(self) -> Decimal:
        return sum((amount for _, amount in self.flat_fees), Decimal("0"))


@dataclass
class InFlightOrder:
    """An order that has been placed but not yet fully resolved."""

    client_order_id: str
    trading_pair: str
    order_type: OrderType
    trade_type: TradeType
    amount: Decimal
    price: Decimal
    status: OrderStatus = OrderStatus.PENDING_CREATE
    filled_amount: Decimal = Decimal("0")
    filled_price: Decimal = Decimal("0")  # volume-weighted average fill price
    fee_paid: Decimal = Decimal("0")
    creation_timestamp: float = 0.0
    last_update_timestamp: float = 0.0
    position_action: PositionAction = PositionAction.NIL
    exchange_order_id: str | None = None
    # Conditional order fields (populated for STOP_LOSS, TAKE_PROFIT, TRAILING_STOP, etc.)
    trigger_price: Decimal | None = None
    trail_amount: Decimal | None = None
    watermark: Decimal | None = None

    @property
    def is_conditional(self) -> bool:
        return self.order_type.is_conditional_type()

    @property
    def is_open(self) -> bool:
        return self.status in (
            OrderStatus.PENDING_CREATE,
            OrderStatus.OPEN,
            OrderStatus.PARTIALLY_FILLED,
        )

    @property
    def is_done(self) -> bool:
        return self.status in (OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.FAILED)

    @property
    def remaining_amount(self) -> Decimal:
        return self.amount - self.filled_amount

    @property
    def base_asset(self) -> str:
        return self.trading_pair.split("-")[0]

    @property
    def quote_asset(self) -> str:
        return self.trading_pair.split("-")[1]

    def update_with_fill(self, fill_price: Decimal, fill_amount: Decimal, fee: Decimal) -> None:
        """Apply a fill to this order, updating VWAP and amounts."""
        self.commit_fill(self.plan_fill(fill_price, fill_amount, fee))

    def plan_fill(
        self, fill_price: Decimal, fill_amount: Decimal, fee: Decimal
    ) -> tuple[Decimal, Decimal, Decimal, OrderStatus]:
        """Compute ``(filled_amount, filled_price, fee_paid, status)`` after a fill, purely."""
        prev_value = self.filled_price * self.filled_amount
        new_value = fill_price * fill_amount
        filled_amount = self.filled_amount + fill_amount
        filled_price = self.filled_price
        if filled_amount > 0:
            filled_price = (prev_value + new_value) / filled_amount
        fee_paid = self.fee_paid + fee
        status = (
            OrderStatus.FILLED if filled_amount >= self.amount else OrderStatus.PARTIALLY_FILLED
        )
        return filled_amount, filled_price, fee_paid, status

    def commit_fill(self, plan: tuple[Decimal, Decimal, Decimal, OrderStatus]) -> None:
        """Assign a plan from :meth:`plan_fill` (cannot raise)."""
        self.filled_amount, self.filled_price, self.fee_paid, self.status = plan


@dataclass
class MatchResult:
    """Result of a matching engine evaluation."""

    fill_price: Decimal
    fill_amount: Decimal
    is_partial: bool = False
    fee: TradeFee = field(default_factory=TradeFee)
    # Per-level (price, qty) consumed by a depth walk; None = engine gave no breakdown.
    consumed_levels: tuple[tuple[Decimal, Decimal], ...] | None = None
