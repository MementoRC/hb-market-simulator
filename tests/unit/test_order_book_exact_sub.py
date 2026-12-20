"""_exact_sub: zero debits are no-ops and precision is bounded for extreme spans."""

from __future__ import annotations

from decimal import Decimal

from market_simulator.simulator.order_book import _exact_sub


def test_zero_debit_returns_level_unchanged() -> None:
    a = Decimal("1E+999999")
    assert _exact_sub(a, Decimal("0E-999999")) is a


def test_extreme_exponent_span_does_not_raise() -> None:
    # Span of ~2e9 digits: exceeds the default exponent limits (Overflow) and any sane precision.
    result = _exact_sub(Decimal("1E+1000000000"), Decimal("1E-1000000000"))
    assert result.is_finite()


def test_ordinary_tiny_debit_stays_exact() -> None:
    assert _exact_sub(Decimal("1"), Decimal("1E-30")) == Decimal("0.999999999999999999999999999999")
