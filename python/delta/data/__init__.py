"""Data ingestion, strict schema & NaN/Inf validation, deduplication, and monotonic ordering."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd


@dataclass(frozen=True, slots=True)
class ValidatedMarketData:
    timestamps_ns: np.ndarray
    opens: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    closes: np.ndarray
    volumes: np.ndarray

    def __len__(self) -> int:
        return int(self.closes.shape[0])


def validate_ohlcv_frame(df: pd.DataFrame, *, deduplicate: bool = True) -> ValidatedMarketData:
    """Validate OHLCV DataFrame: finite values, positive prices, non-negative volume, monotonic timestamps."""
    required = ("timestamp_ns", "open", "high", "low", "close", "volume")
    missing = [col for col in required if col not in df.columns]
    if missing:
        raise ValueError(f"Missing required OHLCV columns: {missing}")
    if df.empty:
        raise ValueError("OHLCV DataFrame is empty")

    work = df.loc[:, list(required)].copy()
    if deduplicate:
        work = work.drop_duplicates(subset=["timestamp_ns"], keep="last")
        work = work.sort_values("timestamp_ns", kind="mergesort")

    ts = work["timestamp_ns"].to_numpy(dtype=np.int64, copy=False)
    if ts.size > 1 and np.any(np.diff(ts) <= 0):
        raise ValueError("Timestamps must be strictly increasing after deduplication")

    arrays: dict[str, np.ndarray] = {}
    for col in ("open", "high", "low", "close", "volume"):
        arr = work[col].to_numpy(dtype=np.float64, copy=False)
        if not np.all(np.isfinite(arr)):
            raise ValueError(f"Column '{col}' contains NaN or Inf")
        if col == "volume":
            if np.any(arr < 0.0):
                raise ValueError("Column 'volume' contains negative values")
        else:
            if np.any(arr <= 0.0):
                raise ValueError(f"Column '{col}' contains non-positive prices")
        arrays[col] = np.ascontiguousarray(arr, dtype=np.float64)

    return ValidatedMarketData(
        timestamps_ns=np.ascontiguousarray(ts, dtype=np.int64),
        opens=arrays["open"],
        highs=arrays["high"],
        lows=arrays["low"],
        closes=arrays["close"],
        volumes=arrays["volume"],
    )


def load_ohlcv_file(path: Path, *, deduplicate: bool = True) -> ValidatedMarketData:
    """Load CSV or Parquet OHLCV file and enforce strict temporal & numeric invariants."""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        df = pd.read_csv(path)
    elif suffix in (".parquet", ".pq"):
        df = pd.read_parquet(path)
    else:
        raise ValueError(f"Unsupported market data format: {path.suffix}")
    return validate_ohlcv_frame(df, deduplicate=deduplicate)


def generate_synthetic_ohlcv(n_bars: int = 1000, seed: int = 42, start_price: float = 100.0) -> ValidatedMarketData:
    """Deterministic geometric-random-walk OHLCV dataset for parity tests and benchmarks."""
    if n_bars <= 0:
        raise ValueError("n_bars must be positive")
    rng = np.random.default_rng(seed)
    rets = rng.normal(loc=0.0002, scale=0.01, size=n_bars)
    closes = start_price * np.cumprod(1.0 + rets)
    opens = np.concatenate(([start_price], closes[:-1]))
    spread = np.abs(rng.normal(loc=0.003, scale=0.002, size=n_bars)) * closes
    highs = np.maximum(opens, closes) + spread
    lows = np.maximum(0.01, np.minimum(opens, closes) - spread)
    volumes = rng.uniform(1_000.0, 50_000.0, size=n_bars)
    timestamps_ns = np.arange(n_bars, dtype=np.int64) * 60_000_000_000 + 1_700_000_000_000_000_000
    return ValidatedMarketData(
        timestamps_ns=np.ascontiguousarray(timestamps_ns, dtype=np.int64),
        opens=np.ascontiguousarray(opens, dtype=np.float64),
        highs=np.ascontiguousarray(highs, dtype=np.float64),
        lows=np.ascontiguousarray(lows, dtype=np.float64),
        closes=np.ascontiguousarray(closes, dtype=np.float64),
        volumes=np.ascontiguousarray(volumes, dtype=np.float64),
    )


__all__ = [
    "ValidatedMarketData",
    "generate_synthetic_ohlcv",
    "load_ohlcv_file",
    "validate_ohlcv_frame",
]
