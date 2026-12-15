"""Input validation for the order book diff CSV loader."""

from __future__ import annotations

import pytest

from market_simulator.replay.data_loader import load_order_book_diffs_csv

HEADER = "timestamp,trading_pair,side,price,quantity\n"


def _csv(tmp_path, body: str):
    path = tmp_path / "diffs.csv"
    path.write_text(HEADER + body)
    return path


def test_valid_sides_and_zero_quantity_load(tmp_path):
    path = _csv(tmp_path, "1,BTC-USDT,buy,100,0\n1,BTC-USDT,sell,101,2\n")
    (diff,) = load_order_book_diffs_csv(path)
    assert len(diff["bid_diffs"]) == 1
    assert len(diff["ask_diffs"]) == 1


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
