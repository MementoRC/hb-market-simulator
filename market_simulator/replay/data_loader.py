"""Historical data loading from CSV and Parquet files.

Loads order book snapshots, trades, and candles into replay-ready format.
Supports both CSV (simple, human-readable) and Parquet (efficient, columnar).
"""

from __future__ import annotations

import csv
import logging
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _parse_optional_bool(value: Any) -> bool | None:
    """Parse a tape flag, preserving missing/blank/null as None (unknown)."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1"):
            return True
        if text in ("false", "0"):
            return False
        return None
    try:
        if value != value:  # NaN (pandas missing)
            return None
    except (TypeError, ValueError):
        return None
    return bool(value)


def load_trades_csv(path: Path, trading_pair: str = "") -> list[dict]:
    """Load trades from a CSV file.

    Expected columns: timestamp, trading_pair, trade_id, price, amount, is_buyer_maker
    If trading_pair is empty, uses the value from each row.

    Returns list of dicts with parsed Decimal values, sorted by timestamp.
    """
    trades = []
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            pair = trading_pair or row.get("trading_pair", "")
            trades.append(
                {
                    "timestamp": float(row["timestamp"]),
                    "trading_pair": pair,
                    "trade_id": row.get("trade_id", ""),
                    "price": Decimal(row["price"]),
                    "amount": Decimal(row["amount"]),
                    "is_buyer_maker": _parse_optional_bool(row.get("is_buyer_maker")),
                }
            )
    trades.sort(key=lambda t: t["timestamp"])
    return trades


def load_candles_csv(path: Path, trading_pair: str = "") -> list[dict]:
    """Load OHLCV candles from a CSV file.

    Expected columns: timestamp, open, high, low, close, volume
    Optional: trading_pair, interval

    Returns list of dicts with parsed Decimal values, sorted by timestamp.
    """
    candles = []
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            pair = trading_pair or row.get("trading_pair", "")
            candles.append(
                {
                    "timestamp": float(row["timestamp"]),
                    "trading_pair": pair,
                    "open": Decimal(row["open"]),
                    "high": Decimal(row["high"]),
                    "low": Decimal(row["low"]),
                    "close": Decimal(row["close"]),
                    "volume": Decimal(row["volume"]),
                    "interval": row.get("interval", "1m"),
                }
            )
    candles.sort(key=lambda c: c["timestamp"])
    return candles


def load_order_book_snapshots_csv(path: Path, trading_pair: str = "") -> list[dict]:
    """Load order book snapshots from CSV.

    Expected columns: timestamp, side, price, quantity
    Groups by (timestamp, trading pair) to form snapshots.

    Returns list of dicts: {timestamp, trading_pair, bids: [...], asks: [...]}
    """
    rows_by_group: dict[tuple[float, str], dict] = {}

    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts = float(row["timestamp"])
            pair = _require_pair(trading_pair or row.get("trading_pair", "") or "")
            group = (ts, pair)
            if group not in rows_by_group:
                rows_by_group[group] = {
                    "timestamp": ts,
                    "trading_pair": pair,
                    "bids": [],
                    "asks": [],
                }
            entry = (Decimal(row["price"]), _diff_quantity(row["quantity"]))
            key = "bids" if _is_bid_side(row["side"]) else "asks"
            rows_by_group[group][key].append(entry)

    return sorted(rows_by_group.values(), key=lambda s: s["timestamp"])


def _is_bid_side(side: str) -> bool:
    """True for bid/buy, False for ask/sell; any other value raises ``ValueError``."""
    normalized = side.strip().lower()
    if normalized in ("bid", "buy"):
        return True
    if normalized in ("ask", "sell"):
        return False
    raise ValueError(f"Invalid order book diff side {side!r}; expected bid, buy, ask or sell")


def _diff_quantity(raw: object) -> Decimal:
    """Parse a diff quantity; negative sizes are rejected (zero deletes the level)."""
    try:
        quantity = Decimal(str(raw))
    except InvalidOperation as err:
        raise ValueError(f"Invalid order book diff quantity {raw!r}") from err
    if not quantity.is_finite():
        raise ValueError(f"Non-finite order book diff quantity {quantity}")
    if quantity < 0:
        raise ValueError(f"Negative order book diff quantity {quantity}; use 0 to delete a level")
    return quantity


def _require_pair(pair: str) -> str:
    if not pair or not pair.strip():
        raise ValueError(
            "Order book diffs need a trading pair: pass trading_pair or add a trading_pair column"
        )
    return pair


def load_order_book_diffs_csv(path: Path, trading_pair: str = "") -> list[dict]:
    """Load incremental order book updates from CSV.

    Expected columns: timestamp, side, price, quantity (absolute size; 0 deletes the level).
    Groups by timestamp.

    Returns list of dicts: {timestamp, trading_pair, bid_diffs: [...], ask_diffs: [...]}
    """
    rows_by_ts: dict[tuple[float, str], dict] = {}

    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ts = float(row["timestamp"])
            pair = _require_pair(trading_pair or row.get("trading_pair", "") or "")
            group = (ts, pair)
            if group not in rows_by_ts:
                rows_by_ts[group] = {
                    "timestamp": ts,
                    "trading_pair": pair,
                    "bid_diffs": [],
                    "ask_diffs": [],
                }
            entry = (Decimal(row["price"]), _diff_quantity(row["quantity"]))
            key = "bid_diffs" if _is_bid_side(row["side"]) else "ask_diffs"
            rows_by_ts[group][key].append(entry)

    return sorted(rows_by_ts.values(), key=lambda s: s["timestamp"])


def load_order_book_diffs_parquet(path: Path, trading_pair: str = "") -> list[dict]:
    """Load incremental order book updates from a Parquet file.

    Expected columns: timestamp, side, price, quantity. Optional: trading_pair.
    """
    try:
        import pandas as pd
    except ImportError as err:
        raise ImportError("pandas is required for Parquet support") from err

    try:
        df = pd.read_parquet(path)
    except ImportError as err:
        raise ImportError(
            "A Parquet engine is required to read Parquet files: install pyarrow or fastparquet"
        ) from err
    rows_by_ts: dict[tuple[float, str], dict] = {}
    for _, row in df.iterrows():
        ts = float(row["timestamp"])
        raw_pair = row.get("trading_pair", "")
        pair = _require_pair(trading_pair or ("" if pd.isna(raw_pair) else str(raw_pair)))
        group = (ts, pair)
        if group not in rows_by_ts:
            rows_by_ts[group] = {
                "timestamp": ts,
                "trading_pair": pair,
                "bid_diffs": [],
                "ask_diffs": [],
            }
        entry = (Decimal(str(row["price"])), _diff_quantity(row["quantity"]))
        key = "bid_diffs" if _is_bid_side(str(row["side"])) else "ask_diffs"
        rows_by_ts[group][key].append(entry)

    return sorted(rows_by_ts.values(), key=lambda s: s["timestamp"])


def load_trades_parquet(path: Path, trading_pair: str = "") -> list[dict]:
    """Load trades from a Parquet file.

    Expected columns: timestamp, price, amount, is_buyer_maker
    Optional: trading_pair, trade_id
    """
    try:
        import pandas as pd
    except ImportError as err:
        raise ImportError("pandas is required for Parquet support") from err

    df = pd.read_parquet(path)
    trades: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        pair = trading_pair or str(row.get("trading_pair", ""))
        trades.append(
            {
                "timestamp": float(row["timestamp"]),
                "trading_pair": pair,
                "trade_id": str(row.get("trade_id", "")),
                "price": Decimal(str(row["price"])),
                "amount": Decimal(str(row["amount"])),
                "is_buyer_maker": _parse_optional_bool(row.get("is_buyer_maker")),
            }
        )
    trades.sort(key=lambda t: t["timestamp"])
    return trades


def load_candles_parquet(path: Path, trading_pair: str = "") -> list[dict]:
    """Load OHLCV candles from a Parquet file."""
    try:
        import pandas as pd
    except ImportError as err:
        raise ImportError("pandas is required for Parquet support") from err

    df = pd.read_parquet(path)
    candles: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        pair = trading_pair or str(row.get("trading_pair", ""))
        candles.append(
            {
                "timestamp": float(row["timestamp"]),
                "trading_pair": pair,
                "open": Decimal(str(row["open"])),
                "high": Decimal(str(row["high"])),
                "low": Decimal(str(row["low"])),
                "close": Decimal(str(row["close"])),
                "volume": Decimal(str(row["volume"])),
                "interval": str(row.get("interval", "1m")),
            }
        )
    candles.sort(key=lambda c: c["timestamp"])
    return candles


def auto_load(path: Path, data_type: str, trading_pair: str = "") -> list[dict]:
    """Auto-detect file format and load data.

    Args:
        path: Path to CSV or Parquet file.
        data_type: One of "trades", "candles", "order_book_snapshots",
            "order_book_diffs".
        trading_pair: Override trading pair for all records.
    """
    suffix = path.suffix.lower()
    loaders = {
        ("trades", ".csv"): load_trades_csv,
        ("trades", ".parquet"): load_trades_parquet,
        ("candles", ".csv"): load_candles_csv,
        ("candles", ".parquet"): load_candles_parquet,
        ("order_book_snapshots", ".csv"): load_order_book_snapshots_csv,
        ("order_book_diffs", ".csv"): load_order_book_diffs_csv,
        ("order_book_diffs", ".parquet"): load_order_book_diffs_parquet,
    }
    loader = loaders.get((data_type, suffix))
    if loader is None:
        raise ValueError(f"No loader for data_type={data_type!r}, format={suffix!r}")
    return loader(path, trading_pair)
