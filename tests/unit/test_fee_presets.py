"""Tests for venue fee presets and TieredFeeModel."""

from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest

from market_simulator.core.types import OrderType, TradeType
from market_simulator.simulator.exchange import SimulatedExchange, SimulatedExchangeConfig
from market_simulator.simulator.fee_model import FlatFeeModel
from market_simulator.simulator.fee_presets import (
    TieredFeeModel,
    fee_model_for_venue,
    get_fee_schedule,
)
from market_simulator.simulator.matching_engine import ImmediateFillEngine

SPOT_BOUNDS = [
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


def _exchange(fee_model) -> SimulatedExchange:
    config = SimulatedExchangeConfig(
        name="kraken_sim",
        trading_pairs=["BTC-USDT"],
        initial_balances={"USDT": Decimal("100000"), "BTC": Decimal("10")},
    )
    ex = SimulatedExchange(
        config=config, matching_engine=ImmediateFillEngine(), fee_model=fee_model
    )
    ex.get_order_book("BTC-USDT").apply_snapshot(
        bids=[(Decimal("50000"), Decimal("5"))], asks=[(Decimal("50100"), Decimal("5"))]
    )
    ex.ready = True
    return ex


class TestTierSelection:
    @pytest.mark.parametrize(("bound", "maker", "taker"), SPOT_BOUNDS)
    def test_exactly_at_bound_selects_that_tier(self, bound, maker, taker):
        model = fee_model_for_venue("kraken", thirty_day_volume_usd=Decimal(bound))
        assert model.maker_rate == Decimal(maker)
        assert model.taker_rate == Decimal(taker)

    @pytest.mark.parametrize("index", range(1, len(SPOT_BOUNDS)))
    def test_just_below_bound_selects_previous_tier(self, index):
        bound = SPOT_BOUNDS[index][0]
        _, maker, taker = SPOT_BOUNDS[index - 1]
        model = fee_model_for_venue(
            "kraken", thirty_day_volume_usd=Decimal(bound) - Decimal("0.01")
        )
        assert model.maker_rate == Decimal(maker)
        assert model.taker_rate == Decimal(taker)
        assert model.tier == index

    def test_above_top_bound_stays_top_tier(self):
        model = fee_model_for_venue("kraken", thirty_day_volume_usd=Decimal("9e12"))
        assert model.tier == len(SPOT_BOUNDS)

    def test_tier_by_index(self):
        model = fee_model_for_venue("kraken", tier=3)
        assert (model.maker_rate, model.taker_rate) == (Decimal("0.0022"), Decimal("0.0038"))
        assert model.tier == 3

    def test_default_is_tier_one(self):
        model = fee_model_for_venue("kraken")
        assert model.tier == 1
        assert (model.maker_rate, model.taker_rate) == (Decimal("0.0040"), Decimal("0.0080"))

    def test_both_args_error(self):
        with pytest.raises(ValueError, match="only one"):
            fee_model_for_venue("kraken", tier=2, thirty_day_volume_usd=Decimal("1"))

    def test_negative_volume_error(self):
        with pytest.raises(ValueError, match="volume"):
            fee_model_for_venue("kraken", thirty_day_volume_usd=Decimal("-1"))


class TestLookupErrors:
    def test_unknown_venue(self):
        with pytest.raises(ValueError, match="Unknown venue"):
            fee_model_for_venue("nowhere")

    def test_unknown_schedule(self):
        with pytest.raises(ValueError, match="Unknown schedule"):
            fee_model_for_venue("kraken", "futures")

    @pytest.mark.parametrize("tier", [0, -1, 18])
    def test_unknown_tier(self, tier):
        with pytest.raises(ValueError, match="Unknown tier"):
            fee_model_for_venue("kraken", tier=tier)

    def test_case_insensitive(self):
        model = fee_model_for_venue("KrAkEn", "SPOT", tier=2)
        assert model.maker_rate == Decimal("0.0030")


class TestScheduleData:
    def test_metadata(self):
        sched = get_fee_schedule("kraken")
        assert sched.source_url == "https://www.kraken.com/pro/fees"
        assert sched.retrieved == "2026-11-30"
        assert len(sched.tiers) == 17

    def test_rates_are_decimal_fractions(self):
        for name in ("spot", "stable_fx"):
            for t in get_fee_schedule("kraken", name).tiers:
                assert isinstance(t.maker, Decimal)
                assert isinstance(t.taker, Decimal)
                assert isinstance(t.volume_lower_bound_usd, Decimal)
                assert Decimal(0) <= t.maker < 1
                assert Decimal(0) < t.taker < 1

    def test_frozen(self):
        sched = get_fee_schedule("kraken")
        with pytest.raises(FrozenInstanceError):
            sched.venue = "x"  # type: ignore[misc]

    def test_stable_fx_selection(self):
        sched = get_fee_schedule("kraken", "stable_fx")
        assert len(sched.tiers) == 8
        m = fee_model_for_venue("kraken", "stable_fx", thirty_day_volume_usd=Decimal("50000"))
        assert (m.maker_rate, m.taker_rate) == (Decimal("0.0016"), Decimal("0.0016"))
        top = fee_model_for_venue("kraken", "stable_fx", tier=8)
        assert (top.maker_rate, top.taker_rate) == (Decimal("0"), Decimal("0.00001"))


class TestDiscount:
    def test_discount_floored_at_zero(self):
        model = fee_model_for_venue("kraken", tier=12, discount=Decimal("0.0002"))
        assert model.maker_rate == Decimal("0")
        assert model.taker_rate == Decimal("0.0008")

    def test_discount_subtracted_from_both(self):
        model = fee_model_for_venue("kraken", tier=1, discount=Decimal("0.0002"))
        assert model.maker_rate == Decimal("0.0038")
        assert model.taker_rate == Decimal("0.0078")

    def test_negative_discount_error(self):
        with pytest.raises(ValueError, match="discount"):
            fee_model_for_venue("kraken", discount=Decimal("-0.1"))


class TestCalculateFee:
    def test_limit_maker_uses_maker_rate_quote_currency(self):
        model = fee_model_for_venue("kraken", tier=2)
        fee = model.calculate_fee(
            "BTC-USDT", TradeType.BUY, OrderType.LIMIT_MAKER, Decimal("1"), Decimal("50000")
        )
        assert fee.percent == Decimal("0.0030")
        assert fee.flat_fees == [("USDT", Decimal("150"))]

    @pytest.mark.parametrize("order_type", [OrderType.MARKET, OrderType.LIMIT])
    def test_other_orders_use_taker_rate(self, order_type):
        model = fee_model_for_venue("kraken", tier=2)
        fee = model.calculate_fee(
            "BTC-USDT", TradeType.SELL, order_type, Decimal("1"), Decimal("50000")
        )
        assert fee.percent == Decimal("0.0060")

    def test_is_maker_override(self):
        model = fee_model_for_venue("kraken", tier=2)
        args = ("BTC-USDT", TradeType.BUY, OrderType.LIMIT, Decimal("1"), Decimal("50000"))
        assert model.calculate_fee(*args, is_maker=True).percent == Decimal("0.0030")
        assert model.calculate_fee(*args, is_maker=None).percent == Decimal("0.0060")
        maker_args = ("BTC-USDT", TradeType.BUY, OrderType.LIMIT_MAKER, Decimal("1"), Decimal("1"))
        assert model.calculate_fee(*maker_args, is_maker=False).percent == Decimal("0.0060")


class TestExchangeEndToEnd:
    def test_limit_maker_fill_charges_maker_fee(self):
        ex = _exchange(TieredFeeModel(get_fee_schedule("kraken"), tier=2))
        ex.buy("BTC-USDT", Decimal("1"), OrderType.LIMIT_MAKER, Decimal("50000"))
        ex.process_tick(1.0)
        # 50000 + 0.30% maker fee (150)
        assert ex.get_balance("USDT") == Decimal("100000") - Decimal("50000") - Decimal("150")

    def test_market_order_charges_taker_fee(self):
        ex = _exchange(fee_model_for_venue("kraken", tier=2))
        ex.buy("BTC-USDT", Decimal("1"), OrderType.MARKET, Decimal("0"))
        # fill at ask 50100 + 0.60% taker fee (300.6)
        assert ex.get_balance("USDT") == Decimal("100000") - Decimal("50100") - Decimal("300.6")

    def test_process_fill_is_maker_override_changes_rate(self):
        ex = _exchange(fee_model_for_venue("kraken", tier=2))
        order_id = ex.buy("BTC-USDT", Decimal("1"), OrderType.LIMIT, Decimal("40000"))
        order = ex.in_flight_orders[order_id]
        before = ex.get_balance("USDT")
        ex._process_fill(order, Decimal("40000"), Decimal("1"), is_maker=True)
        # maker 0.30% of 40000 = 120, not taker 240
        assert before - ex.get_balance("USDT") == Decimal("40000") + Decimal("120")


class TestFlatFeeRegression:
    def test_flat_unchanged(self):
        model = FlatFeeModel(maker_rate=Decimal("0.001"), taker_rate=Decimal("0.002"))
        args = ("BTC-USDT", TradeType.BUY, OrderType.LIMIT_MAKER, Decimal("1"), Decimal("100"))
        assert model.calculate_fee(*args).percent == Decimal("0.001")
        assert model.calculate_fee(*args, is_maker=False).percent == Decimal("0.002")
        market = ("BTC-USDT", TradeType.BUY, OrderType.MARKET, Decimal("1"), Decimal("100"))
        assert model.calculate_fee(*market).flat_fees == [("USDT", Decimal("0.2"))]


_CALC_ARGS = ("BTC-USDT", TradeType.BUY)
_AMT_PRICE = (Decimal("1"), Decimal("100"))


class TestMakerOverride:
    """None = default rule, True = maker, False = taker (all models)."""

    @pytest.mark.parametrize(
        "model",
        [
            FlatFeeModel(maker_rate=Decimal("0.001"), taker_rate=Decimal("0.002")),
            TieredFeeModel(get_fee_schedule("kraken"), tier=2),
        ],
    )
    def test_calculate_fee_and_fee_rate_agree(self, model):
        for order_type in (OrderType.LIMIT_MAKER, OrderType.LIMIT, OrderType.MARKET):
            for flag in (None, True, False):
                fee = model.calculate_fee(*_CALC_ARGS, order_type, *_AMT_PRICE, is_maker=flag)
                assert fee.percent == model.fee_rate(order_type, flag)
                maker = order_type == OrderType.LIMIT_MAKER if flag is None else flag
                expected = model.maker_rate if maker else model.taker_rate
                assert fee.percent == expected

    def test_false_overrides_limit_maker(self):
        model = TieredFeeModel(get_fee_schedule("kraken"), tier=2)
        assert model.fee_rate(OrderType.LIMIT_MAKER, False) == Decimal("0.0060")
        assert model.fee_rate(OrderType.MARKET, True) == Decimal("0.0030")


class TestConnectorGetFee:
    def _core(self, fee_model):
        from market_simulator.connector.core import SimulatedConnectorCore

        return SimulatedConnectorCore(
            config=SimulatedExchangeConfig(name="k", trading_pairs=["BTC-USDT"]),
            fee_model=fee_model,
        )

    def _fee(self, core, order_type, is_maker=None):
        return core.get_fee(
            "BTC", "USDT", order_type, TradeType.BUY, Decimal("1"), Decimal("100"), is_maker
        )

    def test_tiered_estimate_matches_fill(self):
        model = TieredFeeModel(get_fee_schedule("kraken"), tier=2)
        core = self._core(model)
        assert self._fee(core, OrderType.LIMIT_MAKER).percent == Decimal("0.0030")
        assert self._fee(core, OrderType.MARKET).percent == Decimal("0.0060")
        for order_type in (OrderType.LIMIT_MAKER, OrderType.MARKET):
            for flag in (None, True, False):
                charged = model.calculate_fee(
                    *_CALC_ARGS, order_type, *_AMT_PRICE, is_maker=flag
                ).percent
                assert self._fee(core, order_type, flag).percent == charged

    def test_false_override_gives_taker_for_limit_maker(self):
        core = self._core(FlatFeeModel(Decimal("0.001"), Decimal("0.002")))
        assert self._fee(core, OrderType.LIMIT_MAKER, False).percent == Decimal("0.002")
        assert self._fee(core, OrderType.LIMIT_MAKER, None).percent == Decimal("0.001")
        assert self._fee(core, OrderType.MARKET, True).percent == Decimal("0.001")

    def test_zero_model(self):
        from market_simulator.simulator.fee_model import ZeroFeeModel

        assert self._fee(self._core(ZeroFeeModel()), OrderType.MARKET).percent == Decimal(0)

    def test_custom_model_default_fee_rate(self):
        from market_simulator.core.types import TradeFee
        from market_simulator.simulator.fee_model import FeeModel

        class Custom(FeeModel):
            def calculate_fee(
                self, trading_pair, trade_type, order_type, amount, price, is_maker=None
            ):
                return TradeFee(percent=Decimal("0.05") if is_maker else Decimal("0.07"))

        core = self._core(Custom())
        assert self._fee(core, OrderType.MARKET, True).percent == Decimal("0.05")
        assert self._fee(core, OrderType.MARKET).percent == Decimal("0.07")
