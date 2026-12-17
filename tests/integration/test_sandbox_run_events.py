"""Event-driven SandboxEngine.run_events: no-look-ahead ordering over a recorded tape."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from data_type_primitives.common import TradeType as DtpTradeType
from data_type_primitives.order_book import OrderBookEntry
from data_type_primitives.tape import (
    BookDeltaRecord,
    BookSnapshotRecord,
    QuoteRecord,
    TapeWriter,
    TradeRecord,
    ns_to_seconds,
)

from market_simulator.core.types import OrderType as SimOrderType
from market_simulator.core.types import TradeType
from market_simulator.hb_compat.sandbox_engine import SandboxConfig, SandboxEngine
from market_simulator.replay.replay_source import ReplayDataSource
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
                    seq=i,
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
        self.filled_at_placement: Decimal | None = None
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
            # State right after placement, inside the placing record's callback.
            self.filled_at_placement = exchange.get_in_flight_order(self.order_id).filled_amount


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
        assert rec.filled_at_placement == Decimal("0")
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
        assert rec.filled_at_placement == Decimal("0")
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

    def test_market_order_fills_immediately_against_current_book(self, tmp_path):
        """Pins option (b): MARKET orders execute at placement against already-seen data."""
        engine = _engine(_write_tape(tmp_path / "t.tape", [BASE_NS + MS]))
        seen: dict[str, tuple[Decimal, Decimal]] = {}

        def on_event(event, connectors) -> None:
            if "snapshot" in seen:
                return
            ex = connectors["sim_ex"].sim_exchange
            oid = ex.buy(PAIR, Decimal("0.1"), SimOrderType.MARKET, Decimal("0"))
            order = ex.get_in_flight_order(oid)
            seen["snapshot"] = (order.filled_amount, order.filled_price)

        engine.run_events(on_event)

        assert seen["snapshot"] == (Decimal("0.1"), Decimal("50100"))

    def test_window_starting_mid_stream_warms_up_book_silently(self, tmp_path):
        path = tmp_path / "t.tape"
        with TapeWriter(path) as writer:
            writer.write(
                BookSnapshotRecord(
                    venue="v",
                    trading_pair=PAIR,
                    recv_ts_ns=BASE_NS,
                    seq=0,
                    bids=(OrderBookEntry(price=Decimal("100"), quantity=Decimal("5")),),
                    asks=(OrderBookEntry(price=Decimal("101"), quantity=Decimal("5")),),
                )
            )
            writer.write(
                BookDeltaRecord(
                    venue="v",
                    trading_pair=PAIR,
                    recv_ts_ns=BASE_NS + MS,
                    seq=0,
                    bids=(OrderBookEntry(price=Decimal("99"), quantity=Decimal("2")),),
                    asks=(),
                )
            )
            writer.write(
                TradeRecord(
                    venue="v",
                    trading_pair=PAIR,
                    recv_ts_ns=BASE_NS + 2 * MS,
                    seq=0,
                    price=Decimal("100"),
                    size=Decimal("1"),
                    side=DtpTradeType.SELL,
                    trade_id="in-window",
                )
            )
        engine = _engine(path, (ns_to_seconds(BASE_NS + 2 * MS), ns_to_seconds(BASE_NS + 3 * MS)))
        depth: list = []
        seen: list[str] = []

        def on_event(event, connectors) -> None:
            seen.append(event.data.get("trade_id", ""))
            book = connectors["sim_ex"].sim_exchange.get_order_book(PAIR)
            depth.append(book.get_depth(TradeType.BUY, 10))

        result = engine.run_events(on_event)

        assert seen == ["in-window"]
        assert result.ticks_processed == 1
        assert depth[0] == [(Decimal("100"), Decimal("5")), (Decimal("99"), Decimal("2"))]

    def test_multi_exchange_events_route_to_their_own_exchange(self):
        def _source(pair: str, bid: str) -> ReplayDataSource:
            source = ReplayDataSource()
            source.add_order_book_snapshots(
                [
                    {
                        "timestamp": 1000.0,
                        "trading_pair": pair,
                        "bids": [(Decimal(bid), Decimal("1"))],
                        "asks": [(Decimal(bid) + 1, Decimal("1"))],
                    }
                ]
            )
            return source

        config = SandboxConfig(
            exchanges=[
                SimulatedExchangeConfig(
                    name="sim_a", trading_pairs=["BTC-USDT"], initial_balances={"USDT": Decimal(1)}
                ),
                SimulatedExchangeConfig(
                    name="sim_b", trading_pairs=["ETH-USDT"], initial_balances={"USDT": Decimal(1)}
                ),
            ],
        )
        engine = SandboxEngine(config)
        engine.add_replay_data("sim_a", _source("BTC-USDT", "50000"))
        engine.add_replay_data("sim_b", _source("ETH-USDT", "3000"))

        engine.run_events()

        book_a = engine.get_connector("sim_a").sim_exchange.get_order_book("BTC-USDT")
        book_b = engine.get_connector("sim_b").sim_exchange.get_order_book("ETH-USDT")
        assert book_a.best_bid == Decimal("50000")
        assert book_b.best_bid == Decimal("3000")

    def test_inferred_window_is_the_union_over_all_added_tapes(self, tmp_path):
        first = _write_tape(tmp_path / "a.tape", [BASE_NS + MS])
        later = tmp_path / "b.tape"
        with TapeWriter(later) as writer:
            writer.write(
                TradeRecord(
                    venue="v",
                    trading_pair=PAIR,
                    recv_ts_ns=BASE_NS + 10 * MS,
                    seq=1,
                    price=Decimal("48000"),
                    size=Decimal("1"),
                    side=DtpTradeType.SELL,
                    trade_id="later",
                )
            )
        engine = _engine(first)
        engine.add_tape("sim_ex", later)
        seen: list[str] = []

        engine.run_events(lambda e, c: seen.append(e.data.get("trade_id", "snapshot")))

        # b.tape restarts seq at 1: a session break emits an empty-book reset (a "snapshot")
        assert seen == ["snapshot", "t1", "snapshot", "later"]

    def test_limit_order_fills_by_trade_through_on_quote_built_book(self, tmp_path):
        path = tmp_path / "q.tape"
        with TapeWriter(path) as writer:
            writer.write(
                QuoteRecord(
                    venue="v",
                    trading_pair=PAIR,
                    recv_ts_ns=BASE_NS + MS,
                    seq=0,
                    bid_price=Decimal("50000"),
                    bid_size=Decimal("5"),
                    ask_price=Decimal("50100"),
                    ask_size=Decimal("5"),
                )
            )
            for i, ns in enumerate((BASE_NS + 2 * MS, BASE_NS + 3 * MS)):
                writer.write(
                    TradeRecord(
                        venue="v",
                        trading_pair=PAIR,
                        recv_ts_ns=ns,
                        seq=i,
                        price=Decimal("48000"),
                        size=Decimal("1"),
                        side=DtpTradeType.SELL,
                        trade_id=f"t{i + 1}",
                    )
                )
        engine = _engine(path)
        rec = _Recorder(engine, place_on="snapshot")

        result = engine.run_events(rec)

        assert rec.seen == ["snapshot", "t1", "t2"]
        assert rec.filled_after["t1"] == Decimal("0.1")
        assert result.orders_filled == 1

    def test_order_placed_on_last_record_never_fills(self, tmp_path):
        engine, rec, result = _run(tmp_path, [BASE_NS + MS, BASE_NS + 2 * MS], place_on="t2")

        assert rec.filled_after == {}
        order = engine.get_connector("sim_ex").sim_exchange.get_in_flight_order(rec.order_id)
        assert order.filled_amount == Decimal("0")
        assert result.orders_filled == 0
