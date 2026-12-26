"""Research-only synchronized equity panel, causal features and purged labels."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import hashlib
import json

import numpy as np

from finance_model.evaluation.global_forecasters import load_market_histories
from finance_model.evaluation.neural_walk_forward import expanding_folds


FEATURES = (
    "log_return_1", "log_return_5", "log_return_20",
    "realized_vol_5", "realized_vol_20", "relative_log_volume",
    "intraday_log_range", "market_return_1", "cross_section_residual",
)


@dataclass(frozen=True)
class Panel:
    times: tuple[str, ...]
    assets: tuple[str, ...]
    features: np.ndarray  # (T, A, F)
    returns: np.ndarray  # (T, A), first row zero and warm-up excluded
    prices: np.ndarray
    data_hash: str
    manifest_hash: str
    metadata: dict


def panel_from_arrays(times, assets, prices, volume, high, low, *, data_hash,
                      manifest_hash, metadata):
    """Input must be a common, ordered decision-time grid; no imputation."""
    parsed = [datetime.fromisoformat(t.replace("Z", "+00:00")) for t in times]
    if any(t.utcoffset() is None for t in parsed) or any(a >= b for a,b in zip(parsed,parsed[1:])):
        raise ValueError("Decision timestamps must be timezone-aware and strictly ordered")
    prices, volume, high, low = [np.asarray(a, dtype=np.float64) for a in (prices, volume, high, low)]
    if (prices.ndim != 2 or len(prices) != len(times) or prices.shape[1] != len(assets)
            or len(assets) < 2 or len(set(assets)) != len(assets)
            or len(set(times)) != len(times) or len(times) < 25
            or any(a.shape != prices.shape or not np.isfinite(a).all() for a in (prices, volume, high, low))
            or (prices <= 0).any() or (volume < 0).any() or (low <= 0).any() or (high < low).any()):
        raise ValueError("Invalid synchronized panel")
    lp = np.log(prices)
    returns = np.zeros_like(prices)
    returns[1:] = np.diff(lp, axis=0)
    features = np.zeros((*prices.shape, len(FEATURES)), dtype=np.float64)
    lv = np.log1p(volume)
    for t in range(20, len(prices)):
        market = returns[t].mean()
        features[t] = np.stack([
            returns[t], lp[t] - lp[t-5], lp[t] - lp[t-20],
            np.sqrt(np.mean(returns[t-4:t+1] ** 2, axis=0)),
            np.sqrt(np.mean(returns[t-19:t+1] ** 2, axis=0)),
            lv[t] - lv[t-19:t+1].mean(axis=0), np.log(high[t] / low[t]),
            np.full(prices.shape[1], market), returns[t] - market,
        ], axis=-1)
    return Panel(tuple(times), tuple(assets), features, returns, prices,
                 data_hash, manifest_hash, dict(metadata))


def load_panel(dataset: Path, *, instruments=None, price_field="adj_close") -> Panel:
    """Restrict v0 to USD NYSE/NASDAQ exact common decision times.

    Retrospective adjusted prices are an explicit research-only input; source
    manifest hashes establish integrity, not vendor authenticity or PIT truth.
    """
    if price_field not in ("close", "adj_close"):
        raise ValueError("Unsupported price field")
    groups, digest = load_market_histories(dataset)
    manifest_bytes = dataset.with_suffix(".manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    if digest != manifest.get("dataset_sha256"):
        raise ValueError("Dataset manifest hash mismatch")
    available = {}
    excluded = {}
    for (venue, instrument), rows in sorted(groups.items()):
        key = f"{venue}:{instrument}"
        entry = manifest.get("instruments", {}).get(key, {})
        if venue not in ("NYSE", "NASDAQ") or rows[0]["currency"] != "USD":
            excluded[key] = "v0 restricted to USD NYSE/NASDAQ"
            continue
        if entry.get("status") != "FETCHED":
            excluded[key] = "Missing FETCHED manifest status"
            continue
        if any(price_field not in r for r in rows):
            excluded[key] = f"Missing {price_field}"
            continue
        available[key] = rows
    keys = sorted(available) if instruments is None else list(instruments)
    if len(keys) < 2 or len(set(keys)) != len(keys) or any(k not in available for k in keys):
        raise ValueError("Need at least two distinct eligible instruments")
    maps = [{r["_times"][3]: r for r in available[k]} for k in keys]
    times = sorted(set.intersection(*(set(m) for m in maps)))
    if len(times) < 100:
        raise ValueError("Insufficient exact common decision timestamps")
    records = [[m[t] for m in maps] for t in times]
    if any(r["_times"][0] <= times[i-1] for i in range(1, len(times)) for r in records[i]):
        raise ValueError("Future observation overlaps previous decision")
    arrays = [np.array([[r[field] for r in rr] for rr in records], dtype=float)
              for field in (price_field, "volume", "high", "low")]
    meta = {"price_field": price_field, "input_rows": {k: len(available[k]) for k in keys},
            "common_observations": len(times), "excluded": excluded,
            "timestamp_quality": manifest.get("timestamp_quality", "UNVERIFIED"),
            "point_in_time_verified": False, "execution_eligible": False,
            "limitations": ["Fixed available universe; survivorship not controlled",
                            "Horizon counts common observations, not exchange sessions",
                            "Retrospective adjusted closes may contain revisions",
                            "No spread, execution delay, fees or tradable PnL"]}
    return panel_from_arrays([t.isoformat() for t in times], keys, *arrays,
                             data_hash=digest, manifest_hash=hashlib.sha256(manifest_bytes).hexdigest(),
                             metadata=meta)


def targets(panel: Panel, horizons):
    """Return and realized volatility from observations strictly after origin."""
    n, a = panel.prices.shape
    shape = (n, a, len(horizons))
    ret, vol = np.full(shape, np.nan), np.full(shape, np.nan)
    lp = np.log(panel.prices)
    for i, h in enumerate(horizons):
        if type(h) is not int or h < 1 or h >= n:
            raise ValueError("Invalid horizon")
        ret[:-h, :, i] = lp[h:] - lp[:-h]
        c = np.vstack([np.zeros((1, a)), np.cumsum(panel.returns ** 2, axis=0)])
        vol[:-h, :, i] = np.sqrt(np.maximum((c[h+1:] - c[1:-h]) / h, 0))
    return ret, vol


def purged_folds(n, *, lookback, horizons, folds):
    """Events use [origin+1, origin+h]. Require end before next partition."""
    h = max(horizons)
    layout = expanding_folds(n, folds=folds, lookback=lookback+20+h, gap=0)
    for f in layout:
        train = np.arange(20+lookback-1, f.train_end-h)
        val = np.arange(f.validation_start, f.validation_end-h)
        test = np.arange(f.test_start, f.test_end-h)
        if min(len(train), len(val), len(test)) < 2:
            raise ValueError("Insufficient purged origins; expand data or reduce lookback/horizon")
        yield train, val, test
