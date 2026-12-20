"""_exact_sub: zero debits are no-ops and precision is bounded for extreme spans."""

from __future__ import annotations

from decimal import Decimal

import pytest

from market_simulator.simulator.order_book import _exact_sub


def test_zero_debit_returns_level_unchanged() -> None:
    a = Decimal("1E+999999")
    assert _exact_sub(a, Decimal("0E-999999")) is a


def test_extreme_exponent_span_raises_instead_of_losing_debit() -> None:
    # Span of ~2e9 digits: exceeds any sane precision cap, so the debit cannot be exact.
    with pytest.raises(ArithmeticError):
        _exact_sub(Decimal("1E+1000000000"), Decimal("1E-1000000000"))


def test_precision_cap_raises() -> None:
    with pytest.raises(ArithmeticError):
        _exact_sub(Decimal("1E+1500"), Decimal("1E-1500"))


def test_sub_etiny_residue_is_clamped_to_zero() -> None:
    # Exponents far below MIN_EMIN: the 1E-1.5e18 residue is below Etiny, so it is dust.
    a = Decimal("3E-1500000000000000000")
    b = Decimal("2E-1500000000000000000")
    assert _exact_sub(a, b) == 0


def test_dust_level_is_removed_by_apply_trade() -> None:
    from market_simulator.core.types import TradeType
    from market_simulator.simulator.order_book import SimulatedOrderBook

    book = SimulatedOrderBook("BTC-USDT")
    book.apply_snapshot(bids=[], asks=[(Decimal("101"), Decimal("1"))])
    book.apply_trade(Decimal("101"), Decimal("1"), TradeType.BUY)
    assert book.get_depth(TradeType.SELL) == []


def test_ordinary_tiny_debit_stays_exact() -> None:
    assert _exact_sub(Decimal("1"), Decimal("1E-30")) == Decimal("0.999999999999999999999999999999")
