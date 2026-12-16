"""Fill epoch under SandboxEngine: advance only on applied records, reset after replay."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from data_type_primitives.common import TradeType as DtpTradeType
from data_type_primitives.order_book import OrderBookEntry
from data_type_primitives.tape import BookSnapshotRecord, TapeWriter, TradeRecord

from market_simulator.core.types import InFlightOrder, MatchResult
from market_simulator.core.types import OrderType as SimOrderType
from market_simulator.hb_compat.sandbox_engine import SandboxConfig, SandboxEngine
from market_simulator.simulator.exchange import SimulatedExchangeConfig
from market_simulator.simulator.fee_model import ZeroFeeModel
from market_simulator.simulator.matching_engine import MatchingEngine, TradeThroughFillEngine

PAIR = "BTC-USDT"
BASE_NS = 1_700_000_000_000_000_000
SEC = 1_000_000_000
D = Decimal


def _write_tape(path: Path, trade_ns: list[int]) -> Path:
    """Snapshot at BASE_NS, then 1 BTC SELL trades through 48000 at the given ns."""
    with TapeWriter(path) as writer:
        writer.write(
            BookSnapshotRecord(
                venue="v",
                trading_pair=PAIR,
                recv_ts_ns=BASE_NS,
                seq=0,
                bids=(OrderBookEntry(price=D("50000"), quantity=D("5")),),
                asks=(OrderBookEntry(price=D("50100"), quantity=D("5")),),
            )
        )
        for i, ns in enumerate(trade_ns, start=1):
            writer.write(
                TradeRecord(
                    venue="v",
                    trading_pair=PAIR,
                    recv_ts_ns=ns,
                    seq=i,
                    price=D("48000"),
                    size=D("1"),
                    side=DtpTradeType.SELL,
                    trade_id=f"t{i}",
                )
            )
    return path


def _engine(path: Path, matching_engine: MatchingEngine | None = None) -> SandboxEngine:
    config = SandboxConfig(
        start_timestamp=0.0,
        end_timestamp=0.0,
        exchanges=[
            SimulatedExchangeConfig(
                name="sim_ex",
                trading_pairs=[PAIR],
                initial_balances={"USDT": D("1000000"), "BTC": D("2.0")},
            )
        ],
        matching_engine=matching_engine or TradeThroughFillEngine(),
        fee_model=ZeroFeeModel(),
    )
    engine = SandboxEngine(config)
    engine.add_tape("sim_ex", path)
    return engine


class _OnePerTickEngine(MatchingEngine):
    """Tick matching fills at most 1 BTC per call (models one record of depth)."""

    def check_and_match(self, order: InFlightOrder, order_book) -> MatchResult | None:
        if order.remaining_amount <= 0:
            return None
        amount = min(order.remaining_amount, D("1"))
        return MatchResult(
            fill_price=D("100"), fill_amount=amount, is_partial=amount < order.remaining_amount
        )


class _TradeAndTickEngine(_OnePerTickEngine):
    """Fills 1 BTC from a tape trade and 1 BTC from a tick (both hooks)."""

    def match_trade(self, trading_pair, price, amount, aggressor_side, orders):
        return [
            (o, MatchResult(fill_price=price, fill_amount=D("1"), is_partial=True))
            for o in orders
            if o.remaining_amount > 0
        ]


class TestFillEpochOnlyOnAppliedRecords:
    def test_trade_at_start_does_not_fill_again_on_first_step(self, tmp_path):  # A
        # Snapshot and a trade both at BASE_NS (start); the next trade two seconds later.
        path = _write_tape(tmp_path / "t.tape", [BASE_NS, BASE_NS + 2 * SEC])
        engine = _engine(path, _TradeAndTickEngine())
        engine._prepare_connectors()  # noqa: SLF001
        exchange = engine.get_connector("sim_ex").sim_exchange
        order_id = exchange.buy(PAIR, D("3"), SimOrderType.LIMIT, D("49000"))
        filled: list[Decimal] = []

        def on_tick(ts, connectors):
            filled.append(
                connectors["sim_ex"].sim_exchange.get_in_flight_order(order_id).filled_amount
            )

        engine.run(on_tick)

        # t0: the start trade (applied in initialize) filled 1; the step's tick adds nothing
        # (no new record). t1: still no new record. t2: the next applied record fills 1 more.
        assert filled[:3] == [D("1"), D("1"), D("2")]


class TestRecordManagementEndsWithReplay:
    @staticmethod
    def _assert_manual_ticks_fill(engine: SandboxEngine) -> None:
        exchange = engine.get_connector("sim_ex").sim_exchange
        exchange._matching_engine = _OnePerTickEngine()  # noqa: SLF001
        order_id = exchange.buy(PAIR, D("3"), SimOrderType.LIMIT, D("101"))

        amounts = []
        for ts in (1.0, 2.0, 3.0):
            exchange.process_tick(ts)
            amounts.append(exchange.get_in_flight_order(order_id).filled_amount)

        assert amounts == [D("1"), D("2"), D("3")]

    def test_manual_ticks_fill_after_run(self, tmp_path):  # B
        engine = _engine(_write_tape(tmp_path / "t.tape", [BASE_NS + SEC]))
        engine.run()
        self._assert_manual_ticks_fill(engine)

    def test_manual_ticks_fill_after_run_events(self, tmp_path):  # B
        engine = _engine(_write_tape(tmp_path / "t.tape", [BASE_NS + SEC]))
        engine.run_events()
        self._assert_manual_ticks_fill(engine)

    def test_manual_ticks_fill_after_run_raised(self, tmp_path):  # B
        engine = _engine(_write_tape(tmp_path / "t.tape", [BASE_NS + SEC]))

        def boom(*_args):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            engine.run(boom)
        self._assert_manual_ticks_fill(engine)

    def test_manual_ticks_fill_after_run_events_raised(self, tmp_path):  # B
        engine = _engine(_write_tape(tmp_path / "t.tape", [BASE_NS + SEC]))

        def boom(*_args):
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            engine.run_events(boom)
        self._assert_manual_ticks_fill(engine)
