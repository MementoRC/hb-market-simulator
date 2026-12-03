"""Static, versioned per-venue maker/taker fee schedules and a tiered fee model.

Rates are fractions as Decimal (0.40% -> ``Decimal("0.0040")``). Data is
embedded (no network access); every schedule records its source URL and the
date it was retrieved so staleness is visible.

Simulator convention: the fee is charged in the quote currency, exactly like
``FlatFeeModel``. Kraken's fee page does not state the fee currency.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import override

from market_simulator.core.types import OrderType, TradeFee, TradeType
from market_simulator.simulator.fee_model import FeeModel, resolve_is_maker

__all__ = [
    "FEE_SCHEDULES",
    "FeeSchedule",
    "FeeTier",
    "TieredFeeModel",
    "fee_model_for_venue",
    "get_fee_schedule",
]

_ZERO = Decimal(0)


@dataclass(frozen=True)
class FeeTier:
    """One volume tier: rates are fractions (0.40% -> Decimal('0.0040'))."""

    volume_lower_bound_usd: Decimal
    maker: Decimal
    taker: Decimal


@dataclass(frozen=True)
class FeeSchedule:
    """A venue fee schedule, ordered by ascending volume lower bound."""

    venue: str
    schedule: str
    tiers: tuple[FeeTier, ...]
    source_url: str
    retrieved: str  # ISO date


def _tiers(rows: list[tuple[int, str, str]]) -> tuple[FeeTier, ...]:
    return tuple(FeeTier(Decimal(v), Decimal(m), Decimal(t)) for v, m, t in rows)


_KRAKEN_URL = "https://www.kraken.com/pro/fees"
_KRAKEN_RETRIEVED = "2026-11-30"

_KRAKEN_SPOT = FeeSchedule(
    venue="kraken",
    schedule="spot",
    tiers=_tiers(
        [
            (0, "0.0040", "0.0080"),
            (2_500, "0.0030", "0.0060"),
            (10_000, "0.0022", "0.0038"),
            (25_000, "0.0020", "0.0035"),
            (50_000, "0.0015", "0.0030"),
            (100_000, "0.0012", "0.0025"),
            (250_000, "0.0010", "0.0022"),
            (500_000, "0.0008", "0.0020"),
            (1_000_000, "0.0006", "0.0018"),
            (2_500_000, "0.0004", "0.0015"),
            (5_000_000, "0.0002", "0.0012"),
            (10_000_000, "0.0000", "0.0010"),
            (50_000_000, "0.0000", "0.0009"),
            (100_000_000, "0.0000", "0.0008"),
            (250_000_000, "0.0000", "0.0007"),
            (400_000_000, "0.0000", "0.0006"),
            (500_000_000, "0.0000", "0.0005"),
        ]
    ),
    source_url=_KRAKEN_URL,
    retrieved=_KRAKEN_RETRIEVED,
)

# FX: stablecoin-base and pegged-token pairs; tier selected by SPOT crypto volume.
_KRAKEN_STABLE_FX = FeeSchedule(
    venue="kraken",
    schedule="stable_fx",
    tiers=_tiers(
        [
            (0, "0.0020", "0.0020"),
            (50_000, "0.0016", "0.0016"),
            (100_000, "0.0012", "0.0012"),
            (250_000, "0.0008", "0.0008"),
            (500_000, "0.0004", "0.0004"),
            (1_000_000, "0.0002", "0.0002"),
            (10_000_000, "0.0000", "0.0001"),
            (100_000_000, "0.0000", "0.00001"),
        ]
    ),
    source_url=_KRAKEN_URL,
    retrieved=_KRAKEN_RETRIEVED,
)

FEE_SCHEDULES: dict[tuple[str, str], FeeSchedule] = {
    (s.venue, s.schedule): s for s in (_KRAKEN_SPOT, _KRAKEN_STABLE_FX)
}


def get_fee_schedule(venue: str, schedule: str = "spot") -> FeeSchedule:
    """Look up a preset schedule (case-insensitive); ValueError if unknown."""
    key = (venue.lower(), schedule.lower())
    found = FEE_SCHEDULES.get(key)
    if found is not None:
        return found
    venues = sorted({v for v, _ in FEE_SCHEDULES})
    if key[0] not in venues:
        raise ValueError(f"Unknown venue {venue!r}; available: {venues}")
    schedules = sorted(s for v, s in FEE_SCHEDULES if v == key[0])
    raise ValueError(f"Unknown schedule {schedule!r} for venue {venue!r}; available: {schedules}")


class TieredFeeModel(FeeModel):
    """Volume-tiered maker/taker fees from a ``FeeSchedule``.

    Tier is chosen by exactly one of ``tier`` (1-based, as on the venue's page)
    or ``thirty_day_volume_usd`` (fixed; no rolling tracking). With neither,
    tier 1 is used. ``discount`` is subtracted from both rates, floored at 0.
    The discount is opt-in per model instance and is applied to every pair this
    model prices: the venue's list of discount-eligible pairs is deliberately
    not encoded, so callers must construct a discounted model only for pairs
    that qualify (and an undiscounted one for the rest).
    Maker applies to LIMIT_MAKER by default; ``is_maker=True`` forces maker and
    ``is_maker=False`` forces taker (even for LIMIT_MAKER).
    Fee is charged in the quote currency (simulator convention, as FlatFeeModel).
    """

    def __init__(
        self,
        schedule: FeeSchedule,
        *,
        tier: int | None = None,
        thirty_day_volume_usd: Decimal | None = None,
        discount: Decimal = _ZERO,
    ):
        if tier is not None and thirty_day_volume_usd is not None:
            raise ValueError("Specify only one of tier or thirty_day_volume_usd")
        if discount < 0:
            raise ValueError("discount must be >= 0")
        if tier is not None:
            if not 1 <= tier <= len(schedule.tiers):
                raise ValueError(
                    f"Unknown tier {tier} for {schedule.venue}/{schedule.schedule}; "
                    f"valid range is 1..{len(schedule.tiers)}"
                )
            index = tier - 1
        elif thirty_day_volume_usd is not None:
            if thirty_day_volume_usd < 0:
                raise ValueError("thirty_day_volume_usd must be >= 0")
            index = max(
                i
                for i, t in enumerate(schedule.tiers)
                if t.volume_lower_bound_usd <= thirty_day_volume_usd
            )
        else:
            index = 0
        self._schedule = schedule
        self._tier = index + 1
        selected = schedule.tiers[index]
        self._maker_rate = max(selected.maker - discount, _ZERO)
        self._taker_rate = max(selected.taker - discount, _ZERO)

    @property
    def schedule(self) -> FeeSchedule:
        return self._schedule

    @property
    def tier(self) -> int:
        """Selected 1-based tier."""
        return self._tier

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
        return TradeFee(percent=rate, flat_fees=[(quote_currency, amount * price * rate)])


def fee_model_for_venue(
    venue: str,
    schedule: str = "spot",
    *,
    tier: int | None = None,
    thirty_day_volume_usd: Decimal | None = None,
    discount: Decimal = _ZERO,
) -> TieredFeeModel:
    """Build a ``TieredFeeModel`` from a built-in venue preset.

    ``discount`` is opt-in and applies to every pair the returned model prices;
    the venue's eligible-pair list is not encoded, so only pass a discount when
    building a model for pairs that qualify.
    """
    return TieredFeeModel(
        get_fee_schedule(venue, schedule),
        tier=tier,
        thirty_day_volume_usd=thirty_day_volume_usd,
        discount=discount,
    )
