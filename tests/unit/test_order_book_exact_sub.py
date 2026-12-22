"""_exact_sub: zero debits are no-ops and precision is bounded for extreme spans."""

from __future__ import annotations

from decimal import MIN_EMIN, Decimal

import pytest

from market_simulator.core.types import TradeType
from market_simulator.simulator.order_book import SimulatedOrderBook, _exact_sub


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


def test_inexact_subnormal_residue_above_etiny_raises() -> None:
    # prec = digits(2) + span(0) + 2 = 4, so Etiny = MIN_EMIN - 3. The exact residue
    # 1.5 * 10**Etiny lies between Etiny and 2*Etiny: not dust, but not representable.
    etiny = MIN_EMIN - 3
    a = Decimal(f"25E{etiny - 1}")
    b = Decimal(f"10E{etiny - 1}")
    with pytest.raises(ArithmeticError):
        _exact_sub(a, b)


def test_residue_just_below_etiny_is_zero() -> None:
    etiny = MIN_EMIN - 3
    a = Decimal(f"15E{etiny - 1}")
    b = Decimal(f"10E{etiny - 1}")  # residue 0.5 * 10**Etiny
    assert _exact_sub(a, b) == 0


def _book() -> SimulatedOrderBook:
    book = SimulatedOrderBook("BTC-USDT")
    book.apply_snapshot(
        bids=[(Decimal("99"), Decimal("1"))],
        asks=[(Decimal("101"), Decimal("1")), (Decimal("103"), Decimal("2"))],
    )
    return book


def test_plan_skips_further_debits_to_a_consumed_level() -> None:
    book = _book()
    plan = book.plan_debits(
        ((Decimal("101"), Decimal("1")), (Decimal("101"), Decimal("1"))), TradeType.BUY
    )
    assert plan == {Decimal("101"): Decimal("0")}  # not -1: second debit skipped
    sequential = _book()
    sequential.apply_trade(Decimal("101"), Decimal("1"), TradeType.BUY)
    sequential.apply_trade(Decimal("101"), Decimal("1"), TradeType.BUY)
    book.commit_debits(plan, TradeType.BUY, Decimal("101"))
    assert book.get_depth(TradeType.SELL) == sequential.get_depth(TradeType.SELL)


def test_plan_rejects_negative_quantity() -> None:
    book = _book()
    with pytest.raises(ValueError):
        book.plan_debits(((Decimal("101"), Decimal("-1")),), TradeType.BUY)


def test_zero_quantity_is_a_noop_that_still_records_trade_price() -> None:
    book = _book()
    depth = book.get_depth(TradeType.SELL)
    assert book.plan_debits(((Decimal("101"), Decimal("0")),), TradeType.BUY) == {}
    book.apply_trade(Decimal("101"), Decimal("0"), TradeType.BUY)
    assert book.get_depth(TradeType.SELL) == depth
    assert book.last_trade_price == Decimal("101")


def test_replay_zero_quantity_non_authoritative_trade_records_price() -> None:
    from market_simulator.replay.data_types import ReplayEvent, ReplayEventType
    from market_simulator.replay.replay_source import apply_replay_event

    book = _book()
    depth = book.get_depth(TradeType.SELL)
    event = ReplayEvent(
        1.0,
        ReplayEventType.TRADE,
        "BTC-USDT",
        {"price": "101", "amount": "0", "is_buyer_maker": False},
    )
    apply_replay_event(event, {"BTC-USDT": book})
    assert book.last_trade_price == Decimal("101")
    assert book.get_depth(TradeType.SELL) == depth


@pytest.mark.parametrize("bad", ["NaN", "sNaN", "Infinity"])
def test_plan_rejects_non_finite_and_leaves_book_and_cache_unchanged(bad: str) -> None:
    book = _book()
    before = book.get_depth(TradeType.SELL)  # populates the sorted cache
    levels = ((Decimal("101"), Decimal("1")), (Decimal("103"), Decimal(bad)))
    with pytest.raises(ValueError):
        book.plan_debits(levels, TradeType.BUY)
    bad_price = ((Decimal("101"), Decimal("1")), (Decimal(bad), Decimal("1")))
    with pytest.raises(ValueError):
        book.plan_debits(bad_price, TradeType.BUY)
    assert book.get_depth(TradeType.SELL) == before


def test_strict_dust_sized_over_debit_is_rejected_but_lenient_clamps() -> None:
    # Debit 3E-1.5e18 against a level of 2E-1.5e18: the exact difference is below Etiny,
    # which the dust clamp would turn into 0 and hide the over-debit.
    book = SimulatedOrderBook("BTC-USDT")
    book.apply_snapshot(bids=[], asks=[(Decimal("101"), Decimal("2E-1500000000000000000"))])
    over = ((Decimal("101"), Decimal("3E-1500000000000000000")),)
    with pytest.raises(ValueError, match="only"):
        book.plan_debits(over, TradeType.BUY, strict=True)
    assert book.plan_debits(over, TradeType.BUY) == {Decimal("101"): Decimal("0")}  # lenient
    # A legitimate sub-Etiny residue (debit <= available) is still clamped in strict mode.
    ok = ((Decimal("101"), Decimal("1E-1500000000000000000")),)
    assert book.plan_debits(ok, TradeType.BUY, strict=True) == {Decimal("101"): Decimal("0")}


def test_dust_level_is_removed_by_apply_trade() -> None:
    from market_simulator.core.types import TradeType
    from market_simulator.simulator.order_book import SimulatedOrderBook

    book = SimulatedOrderBook("BTC-USDT")
    book.apply_snapshot(bids=[], asks=[(Decimal("101"), Decimal("1"))])
    book.apply_trade(Decimal("101"), Decimal("1"), TradeType.BUY)
    assert book.get_depth(TradeType.SELL) == []


def test_ordinary_tiny_debit_stays_exact() -> None:
    assert _exact_sub(Decimal("1"), Decimal("1E-30")) == Decimal("0.999999999999999999999999999999")
