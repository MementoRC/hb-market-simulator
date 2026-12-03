"""Event-driven SandboxEngine.run_events: no-look-ahead ordering over a recorded tape."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from data_type_primitives.common import TradeType as DtpTradeType
from data_type_primitives.order_book import OrderBookEntry
from data_type_primitives.tape import BookSnapshotRecord, TapeWriter, TradeRecord, ns_to_seconds

from market_simulator.core.types import OrderType as SimOrderType
from market_simulator.hb_compat.sandbox_engine import SandboxConfig, SandboxEngine
from market_simulator.simulator.exchange import SimulatedExchangeConfig
from market_simulator.simulator.fee_model import ZeroFeeModel
from market_simulator.simulator.matching_engine import TradeThroughFillEngine

PAIR = "BTC-USDT"
BASE_NS = 1_700_000_000_000_000_000
MS = 1_000_000


def _write_tape(path: Path, trade_ns: list[int]) -> Path:
    """Snapshot at BASE_NS, then SELL trades t1..tN through 49000 at the given ns."""
    with TapeWriter(path) as writer:
        writer.write(
            BookSnapshotRecord(
                venue="v",
                trading_pair=PAIR,
                recv_ts_ns=BASE_NS,
                seq=0,
                bids=(OrderBookEntry(price=Decimal("50000"), quantity=Decimal("5")),),
                asks=(OrderBookEntry(price=Decimal("50100"), quantity=Decimal("5")),),
            )
        )
        for i, ns in enumerate(trade_ns, start=1):
            writer.write(
                TradeRecord(
                    venue="v",
                    trading_pair=PAIR,
                    recv_ts_ns=ns,
                    seq=i - 1,
                    price=Decimal("48000"),
                    size=Decimal("1"),
                    side=DtpTradeType.SELL,
                    trade_id=f"t{i}",
                )
            )
    return path


def _engine(path: Path, window: tuple[float, float] = (0.0, 0.0)) -> SandboxEngine:
    config = SandboxConfig(
        start_timestamp=window[0],
        end_timestamp=window[1],
        exchanges=[
            SimulatedExchangeConfig(
                name="sim_ex",
                trading_pairs=[PAIR],
                initial_balances={"USDT": Decimal("100000"), "BTC": Decimal("2.0")},
            )
        ],
        matching_engine=TradeThroughFillEngine(),
        fee_model=ZeroFeeModel(),
    )
    engine = SandboxEngine(config)
    engine.add_tape("sim_ex", path)
    return engine


class _Recorder:
    """Places a buy limit through the 48000 trades when trade `place_on` is seen."""

    def __init__(self, engine: SandboxEngine, place_on: str) -> None:
        self.engine = engine
        self.place_on = place_on
        self.order_id: str | None = None
        self.seen: list[str] = []
        self.filled_after: dict[str, Decimal] = {}
        self.clock_ns: list[int] = []

    def __call__(self, event, connectors) -> None:
        exchange = connectors["sim_ex"].sim_exchange
        trade_id = event.data.get("trade_id", "snapshot")
        self.seen.append(trade_id)
        self.clock_ns.append(self.engine.clock.time_ns())
        if self.order_id is not None:
            order = exchange.get_in_flight_order(self.order_id)
            self.filled_after[trade_id] = order.filled_amount
        if trade_id == self.place_on:
            self.order_id = exchange.buy(PAIR, Decimal("0.1"), SimOrderType.LIMIT, Decimal("49000"))


def _run(tmp_path, trade_ns: list[int], place_on: str):
    engine = _engine(_write_tape(tmp_path / "t.tape", trade_ns))
    recorder = _Recorder(engine, place_on)
    result = engine.run_events(recorder)
    return engine, recorder, result


class TestRunEventsNoLookAhead:
    def test_order_fills_only_from_a_later_record(self, tmp_path):
        engine, rec, result = _run(
            tmp_path, [BASE_NS + MS, BASE_NS + 2 * MS, BASE_NS + 3 * MS], place_on="t1"
        )

        assert rec.seen == ["snapshot", "t1", "t2", "t3"]
        # Placed in the callback of t1: the t1 trade (which went through the price) is not used.
        assert rec.filled_after["t2"] == Decimal("0.1")
        order = engine.get_connector("sim_ex").sim_exchange.get_in_flight_order(rec.order_id)
        assert order.filled_price == Decimal("49000")
        assert result.orders_filled == 1
        assert result.ticks_processed == 4

    def test_equal_recv_ts_ns_records_each_get_a_callback_and_obey_rule(self, tmp_path):
        same = BASE_NS + MS
        engine, rec, result = _run(tmp_path, [same, same, same], place_on="t1")

        assert rec.seen == ["snapshot", "t1", "t2", "t3"]
        assert rec.clock_ns == [BASE_NS, same, same, same]
        # t1 and t2 share recv_ts_ns, yet t2 (later in line order) is the first fill source.
        assert rec.filled_after["t2"] == Decimal("0.1")
        assert result.orders_filled == 1

    def test_configured_window_skips_early_and_stops_after_end(self, tmp_path):
        ns = [BASE_NS + i * MS for i in range(1, 5)]  # t1..t4
        path = _write_tape(tmp_path / "t.tape", ns)
        window = (ns_to_seconds(ns[1]), ns_to_seconds(ns[2]))  # t2..t3 inclusive
        engine = _engine(path, window)
        rec = _Recorder(engine, place_on="never")

        result = engine.run_events(rec)

        assert rec.seen == ["t2", "t3"]
        assert rec.clock_ns == [ns[1], ns[2]]
        assert result.ticks_processed == 2

    def test_order_placed_on_last_record_never_fills(self, tmp_path):
        engine, rec, result = _run(tmp_path, [BASE_NS + MS, BASE_NS + 2 * MS], place_on="t2")

        assert rec.filled_after == {}
        order = engine.get_connector("sim_ex").sim_exchange.get_in_flight_order(rec.order_id)
        assert order.filled_amount == Decimal("0")
        assert result.orders_filled == 0
