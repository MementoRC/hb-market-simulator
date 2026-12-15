"""Input validation for the order book diff CSV loader."""

from __future__ import annotations

from decimal import Decimal

import pytest

from market_simulator.replay.data_loader import (
    load_order_book_diffs_csv,
    load_order_book_diffs_parquet,
    load_order_book_snapshots_csv,
)

HEADER = "timestamp,trading_pair,side,price,quantity\n"


def _csv(tmp_path, body: str):
    path = tmp_path / "diffs.csv"
    path.write_text(HEADER + body)
    return path


def test_valid_sides_and_zero_quantity_load(tmp_path):
    path = _csv(tmp_path, "1,BTC-USDT,buy,100,0\n1,BTC-USDT,sell,101,2\n")
    (diff,) = load_order_book_diffs_csv(path)
    assert diff["bid_diffs"] == [(Decimal("100"), Decimal("0"))]
    assert diff["ask_diffs"] == [(Decimal("101"), Decimal("2"))]


def test_invalid_side_rejected(tmp_path):
    with pytest.raises(ValueError, match="side"):
        load_order_book_diffs_csv(_csv(tmp_path, "1,BTC-USDT,sideways,100,1\n"))


def test_negative_quantity_rejected(tmp_path):
    with pytest.raises(ValueError, match="Negative"):
        load_order_book_diffs_csv(_csv(tmp_path, "1,BTC-USDT,bid,100,-1\n"))


def test_missing_trading_pair_rejected(tmp_path):
    with pytest.raises(ValueError, match="trading pair"):
        load_order_book_diffs_csv(_csv(tmp_path, "1,,bid,100,1\n"))


def test_override_supplies_missing_pair(tmp_path):
    (diff,) = load_order_book_diffs_csv(_csv(tmp_path, "1,,bid,100,1\n"), "BTC-USDT")
    assert diff["trading_pair"] == "BTC-USDT"


@pytest.mark.parametrize("raw", ["inf", "-inf", "Infinity", "nan"])
def test_non_finite_quantity_rejected(tmp_path, raw):
    with pytest.raises(ValueError, match="Non-finite"):
        load_order_book_diffs_csv(_csv(tmp_path, f"1,BTC-USDT,bid,100,{raw}\n"))


def test_garbage_quantity_raises_value_error(tmp_path):
    with pytest.raises(ValueError, match="Invalid"):
        load_order_book_diffs_csv(_csv(tmp_path, "1,BTC-USDT,bid,100,abc\n"))


def test_snapshot_missing_pair_rejected(tmp_path):
    with pytest.raises(ValueError, match="trading pair"):
        load_order_book_snapshots_csv(_csv(tmp_path, "1,,bid,100,1\n"))


def test_snapshot_unknown_side_rejected(tmp_path):
    with pytest.raises(ValueError, match="side"):
        load_order_book_snapshots_csv(_csv(tmp_path, "1,BTC-USDT,sideways,100,1\n"))


def test_snapshot_negative_quantity_rejected(tmp_path):
    with pytest.raises(ValueError, match="Negative"):
        load_order_book_snapshots_csv(_csv(tmp_path, "1,BTC-USDT,bid,100,-1\n"))


def test_snapshot_groups_by_timestamp_and_pair(tmp_path):
    body = "1,BTC-USDT,bid,100,1\n1,ETH-USDT,bid,10,2\n1,BTC-USDT,ask,101,3\n"
    snaps = load_order_book_snapshots_csv(_csv(tmp_path, body))
    by_pair = {s["trading_pair"]: s for s in snaps}
    assert len(snaps) == 2
    assert by_pair["BTC-USDT"]["bids"] == [(Decimal("100"), Decimal("1"))]
    assert by_pair["BTC-USDT"]["asks"] == [(Decimal("101"), Decimal("3"))]
    assert by_pair["ETH-USDT"]["bids"] == [(Decimal("10"), Decimal("2"))]
    assert by_pair["ETH-USDT"]["asks"] == []


@pytest.mark.parametrize("null_pair", [None, float("nan")])
def test_parquet_null_pair_rejected(tmp_path, null_pair):
    pd = pytest.importorskip("pandas")
    df = pd.DataFrame(
        {
            "timestamp": [1.0],
            "trading_pair": [null_pair],
            "side": ["bid"],
            "price": [100.0],
            "quantity": [1.0],
        }
    )
    path = tmp_path / "diffs.parquet"
    try:
        df.to_parquet(path)
    except ImportError:
        pytest.skip("no parquet engine installed")
    with pytest.raises(ValueError, match="trading pair"):
        load_order_book_diffs_parquet(path)
