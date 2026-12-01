"""Tests for TradeThroughFillEngine (trade-tape-driven fills)."""

from decimal import Decimal

from market_simulator.core.types import OrderStatus, OrderType, TradeType
from market_simulator.replay.data_types import ReplayEvent, ReplayEventType
from market_simulator.replay.replay_source import apply_replay_event
from market_simulator.simulator.exchange import SimulatedExchange, SimulatedExchangeConfig
from market_simulator.simulator.fee_model import FlatFeeModel, ZeroFeeModel
from market_simulator.simulator.matching_engine import TradeThroughFillEngine

PAIR = "BTC-USDT"
D = Decimal


def _make(fee_model=None) -> tuple[SimulatedExchange, TradeThroughFillEngine]:
    engine = TradeThroughFillEngine()
    ex = SimulatedExchange(
        config=SimulatedExchangeConfig(
            name="t",
            trading_pairs=[PAIR],
            initial_balances={"USDT": D("1000000"), "BTC": D("100")},
        ),
        matching_engine=engine,
        fee_model=fee_model or ZeroFeeModel(),
    )
    ex.get_order_book(PAIR).apply_snapshot(bids=[(D("50000"), D("5"))], asks=[(D("50100"), D("5"))])
    ex.ready = True
    return ex, engine


def _buy(ex, price, amount, otype=OrderType.LIMIT) -> str:
    return ex.buy(PAIR, D(amount), otype, D(price))


def _sell(ex, price, amount, otype=OrderType.LIMIT) -> str:
    return ex.sell(PAIR, D(amount), otype, D(price))


def test_at_price_no_fill_both_sides():
    ex, _ = _make()
    b = _buy(ex, "49000", "1")
    s = _sell(ex, "51000", "1")
    ex.process_trade(PAIR, D("49000"), D("10"), TradeType.SELL)
    ex.process_trade(PAIR, D("51000"), D("10"), TradeType.BUY)
    assert ex.get_in_flight_order(b).filled_amount == 0
    assert ex.get_in_flight_order(s).filled_amount == 0


def test_through_price_fills_buy():
    ex, _ = _make()
    b = _buy(ex, "49000", "1")
    ex.process_trade(PAIR, D("48999"), D("10"), TradeType.SELL)
    assert ex.get_in_flight_order(b).status == OrderStatus.FILLED
    assert ex.get_balance("BTC") == D("101")


def test_through_price_fills_sell_at_limit_price():
    ex, _ = _make()
    s = _sell(ex, "51000", "2")
    ex.process_trade(PAIR, D("51500"), D("10"), TradeType.BUY)
    assert ex.get_balance("BTC") == D("98")
    assert ex.get_balance("USDT") == D("1000000") + D("102000")
    assert ex.get_in_flight_order(s).status == OrderStatus.FILLED
    assert ex.get_in_flight_order(s).filled_amount == D("2")


def test_wrong_aggressor_side_does_not_fill():
    ex, _ = _make()
    b = _buy(ex, "49000", "1")
    ex.process_trade(PAIR, D("48000"), D("10"), TradeType.BUY)
    assert ex.get_in_flight_order(b).filled_amount == 0


def test_partial_fill_leaves_remainder_open():
    ex, _ = _make()
    b = _buy(ex, "49000", "5")
    ex.process_trade(PAIR, D("48000"), D("2"), TradeType.SELL)
    order = ex.get_in_flight_order(b)
    assert order.filled_amount == D("2")
    assert order.remaining_amount == D("3")
    assert order.is_open
    ex.process_trade(PAIR, D("48000"), D("10"), TradeType.SELL)
    assert ex.get_balance("BTC") == D("105")


def test_trade_split_by_price_priority_no_overfill():
    ex, _ = _make()
    low = _buy(ex, "49000", "3")
    high = _buy(ex, "49500", "3")
    ex.process_trade(PAIR, D("48000"), D("4"), TradeType.SELL)
    assert ex.get_in_flight_order(high).filled_amount == D("3")
    assert ex.get_in_flight_order(low).filled_amount == D("1")
    assert ex.get_balance("BTC") == D("104")


def test_ask_side_price_priority_no_overfill():
    ex, _ = _make()
    high = _sell(ex, "51500", "3")
    low = _sell(ex, "51000", "3")
    ex.process_trade(PAIR, D("52000"), D("4"), TradeType.BUY)
    assert ex.get_in_flight_order(low).filled_amount == D("3")
    assert ex.get_in_flight_order(high).filled_amount == D("1")
    assert ex.get_balance("BTC") == D("96")


def test_cancelled_order_not_filled_by_later_trade():
    ex, _ = _make()
    b = _buy(ex, "49000", "1")
    ex.cancel(PAIR, b)
    ex.process_trade(PAIR, D("48000"), D("10"), TradeType.SELL)
    assert ex.get_in_flight_order(b).status == OrderStatus.CANCELLED
    assert ex.get_in_flight_order(b).filled_amount == 0
    assert ex.get_balance("BTC") == D("100")


def test_placement_map_pruned_for_filled_and_cancelled():
    ex, engine = _make()
    filled = _buy(ex, "49000", "1")
    cancelled = _buy(ex, "48000", "1")
    resting = _sell(ex, "60000", "1")
    assert len(engine._placed_seq) == 3
    ex.cancel(PAIR, cancelled)
    ex.process_trade(PAIR, D("48500"), D("1"), TradeType.SELL)  # fills `filled`
    assert ex.get_in_flight_order(filled).status == OrderStatus.FILLED
    ex.process_trade(PAIR, D("1"), D("1"), TradeType.BUY)  # triggers pruning, no fill
    assert set(engine._placed_seq) == {resting}


def test_fifo_within_same_price():
    ex, _ = _make()
    first = _buy(ex, "49000", "2")
    second = _buy(ex, "49000", "2")
    ex.process_trade(PAIR, D("48000"), D("3"), TradeType.SELL)
    assert ex.get_in_flight_order(first).filled_amount == D("2")
    assert ex.get_in_flight_order(second).filled_amount == D("1")


def test_no_look_ahead():
    ex, _ = _make()
    ex.process_trade(PAIR, D("48000"), D("10"), TradeType.SELL)  # before placement
    b = _buy(ex, "49000", "1")
    assert ex.get_in_flight_order(b).filled_amount == 0
    ex.process_tick(1.0)
    assert ex.get_in_flight_order(b).filled_amount == 0
    ex.process_trade(PAIR, D("48000"), D("10"), TradeType.SELL)
    assert ex.get_balance("BTC") == D("101")


def test_missing_side_skipped_and_counted():
    ex, engine = _make()
    b = _buy(ex, "49000", "1")
    ex.process_trade(PAIR, D("40000"), D("10"), None)
    assert engine.skipped_no_side == 1
    assert ex.get_in_flight_order(b).filled_amount == 0


def test_replay_trade_without_side_is_skipped():
    ex, engine = _make()
    b = _buy(ex, "49000", "1")
    ev = ReplayEvent(1.0, ReplayEventType.TRADE, PAIR, {"price": "40000", "amount": "5"})
    apply_replay_event(ev, {PAIR: ex.get_order_book(PAIR)}, on_trade=ex.process_trade)
    assert engine.skipped_no_side == 1
    assert ex.get_in_flight_order(b).filled_amount == 0


def test_replay_trade_with_side_fills():
    ex, _ = _make()
    _buy(ex, "49000", "1")
    ev = ReplayEvent(
        1.0,
        ReplayEventType.TRADE,
        PAIR,
        {"price": "48000", "amount": "5", "is_buyer_maker": True},
    )
    apply_replay_event(ev, {PAIR: ex.get_order_book(PAIR)}, on_trade=ex.process_trade)
    assert ex.get_balance("BTC") == D("101")


def test_book_touch_in_process_tick_does_not_fill():
    ex, _ = _make()
    b = _buy(ex, "50100", "1")  # crosses best ask
    s = _sell(ex, "50000", "1")  # crosses best bid
    ex.process_tick(1.0)
    assert ex.get_in_flight_order(b).filled_amount == 0
    assert ex.get_in_flight_order(s).filled_amount == 0


def test_market_order_unchanged():
    ex, _ = _make()
    ex.buy(PAIR, D("1"), OrderType.MARKET, D("0"))
    assert ex.get_balance("BTC") == D("101")
    assert ex.get_balance("USDT") == D("1000000") - D("50100")


def test_maker_fee_charged_on_resting_fill():
    ex, _ = _make(fee_model=FlatFeeModel())
    before = ex.get_balance("USDT")
    _buy(ex, "49000", "1", OrderType.LIMIT_MAKER)
    ex.process_trade(PAIR, D("48000"), D("1"), TradeType.SELL)
    paid = before - ex.get_balance("USDT")
    assert paid > D("49000")
