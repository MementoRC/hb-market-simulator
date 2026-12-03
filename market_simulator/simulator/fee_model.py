"""Fee models for trade cost calculation.

Pluggable fee calculation: zero, flat-rate, or tiered by volume.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from decimal import Decimal
from typing import override

from market_simulator.core.types import OrderType, TradeFee, TradeType


class FeeModel(ABC):
    """Base class for fee calculation."""

    @abstractmethod
    def calculate_fee(
        self,
        trading_pair: str,
        trade_type: TradeType,
        order_type: OrderType,
        amount: Decimal,
        price: Decimal,
        is_maker: bool | None = None,
    ) -> TradeFee:
        """Calculate the fee for a trade.

        ``is_maker`` lets a caller state that the fill was resting (True) or
        crossing (False); None means "decide from the order type"
        (LIMIT_MAKER is maker, anything else taker). An explicit False always
        yields the taker rate, even for LIMIT_MAKER.
        """
        ...

    def fee_rate(self, order_type: OrderType, is_maker: bool | None = None) -> Decimal:
        """Percentage rate a fill would be charged (used for fee estimates).

        Default derives it from ``calculate_fee`` so custom models work
        unchanged; built-in models override it with a direct lookup.
        """
        return self.calculate_fee(
            "BASE-QUOTE", TradeType.BUY, order_type, Decimal(1), Decimal(1), is_maker
        ).percent


def resolve_is_maker(order_type: OrderType, is_maker: bool | None) -> bool:
    """None -> default rule (LIMIT_MAKER is maker); True/False are explicit."""
    return order_type == OrderType.LIMIT_MAKER if is_maker is None else is_maker


class ZeroFeeModel(FeeModel):
    """No fees charged."""

    @override
    def calculate_fee(
        self,
        trading_pair: str,
        trade_type: TradeType,
        order_type: OrderType,
        amount: Decimal,
        price: Decimal,
        is_maker: bool | None = None,
    ) -> TradeFee:
        return TradeFee()

    @override
    def fee_rate(self, order_type: OrderType, is_maker: bool | None = None) -> Decimal:
        return Decimal(0)


class FlatFeeModel(FeeModel):
    """Flat percentage fee with separate maker/taker rates.

    Maker rate applies to LIMIT_MAKER orders; taker rate to MARKET and LIMIT.
    Fee is charged in the quote currency.
    """

    def __init__(
        self,
        maker_rate: Decimal = Decimal("0.001"),
        taker_rate: Decimal = Decimal("0.001"),
    ):
        self._maker_rate = maker_rate
        self._taker_rate = taker_rate

    @property
    def maker_rate(self) -> Decimal:
        return self._maker_rate

    @property
    def taker_rate(self) -> Decimal:
        return self._taker_rate

    @override
    def fee_rate(self, order_type: OrderType, is_maker: bool | None = None) -> Decimal:
        return self._maker_rate if resolve_is_maker(order_type, is_maker) else self._taker_rate

    @override
    def calculate_fee(
        self,
        trading_pair: str,
        trade_type: TradeType,
        order_type: OrderType,
        amount: Decimal,
        price: Decimal,
        is_maker: bool | None = None,
    ) -> TradeFee:
        rate = self.fee_rate(order_type, is_maker)
        quote_currency = trading_pair.split("-")[1]
        fee_amount = amount * price * rate
        return TradeFee(
            percent=rate,
            flat_fees=[(quote_currency, fee_amount)],
        )
