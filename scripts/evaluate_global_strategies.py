"""PIT-safe, cost-adjusted global strategy evaluation across 8 exchange venues.

Uses research.real_loop.features (causal shift(1)), research.real_loop.backtest
(TransactionCostEngine dynamic costs + 2x cost / 50% liquidity stress overlays),
and research.alpha_factory_v2 (Deflated Sharpe Ratio & single-split PBO).
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from finance_model.evaluation.global_forecasters import load_market_histories
from research.alpha_factory_v2 import AlphaFactoryV2, HypothesisV2, deflated_sharpe, pbo_score
from research.real_loop.backtest import CostModel, backtest_symbol
from research.real_loop.features import compute_features


def evaluate_strategies(dataset_path: Path, fwd_days: int = 5) -> dict:
    groups, digest = load_market_histories(dataset_path)
    costs = CostModel()
    instruments: dict[str, dict] = {}
    is_sharpes: list[float] = []
    oos_sharpes: list[float] = []

    for (venue, instrument), rows in groups.items():
        closes = [float(r["close"]) for r in rows]
        idx = pd.to_datetime([r["event_time"] for r in rows], utc=True)
        # Daily close dataset has no intraday OHLCV columns in PIT JSONL; set H/L=close, unit volume proxy
        frame = pd.DataFrame(
            {
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": [1_000_000.0] * len(closes),
            },
            index=idx,
        )
        mid = int(len(frame) * 0.6)
        as_of_is = frame.index[mid - 1]
        feat_is = compute_features(frame.iloc[:mid], instrument, digest[:12], as_of=as_of_is)
        feat_full = compute_features(frame, instrument, digest[:12])

        bt_is = backtest_symbol(frame.iloc[:mid], feat_is, fwd_days=fwd_days, costs=costs)
        bt_oos = backtest_symbol(frame.iloc[mid:], feat_full.iloc[mid:], fwd_days=fwd_days, costs=costs)

        # Buy-and-hold OOS benchmark (matching period)
        oos_px = frame["close"].iloc[mid:].to_numpy(dtype=np.float64)
        bh_rets = np.diff(oos_px) / np.maximum(oos_px[:-1], 1e-9)
        bh_cum = float(oos_px[-1] / oos_px[0] - 1.0)
        bh_sd = float(np.std(bh_rets)) or 1e-9
        bh_sharpe = float(np.mean(bh_rets) / bh_sd * math.sqrt(252.0))

        dsr_oos = deflated_sharpe(bt_oos.sharpe, n_trials=len(groups), n_obs=max(10, len(frame) - mid))
        is_sharpes.append(bt_is.sharpe)
        oos_sharpes.append(bt_oos.sharpe)

        instruments[f"{venue}:{instrument}"] = {
            "venue": venue,
            "instrument_id": instrument,
            "currency": rows[0]["currency"],
            "bars_is": mid,
            "bars_oos": len(frame) - mid,
            "is_gross_return": bt_is.gross_return,
            "is_net_return": bt_is.net_return,
            "is_sharpe": bt_is.sharpe,
            "oos_gross_return": bt_oos.gross_return,
            "oos_net_return": bt_oos.net_return,
            "oos_sharpe": bt_oos.sharpe,
            "oos_dsr": round(dsr_oos, 4),
            "oos_max_drawdown": bt_oos.max_drawdown,
            "oos_cost_bps": bt_oos.cost_bps,
            "oos_turnover": bt_oos.turnover,
            "oos_trades": bt_oos.n_trades,
            "oos_adversarial": bt_oos.adversarial,
            "buy_and_hold_oos_return": round(bh_cum, 5),
            "buy_and_hold_oos_sharpe": round(bh_sharpe, 3),
            "beats_buy_and_hold_sharpe_oos": bool(bt_oos.sharpe > bh_sharpe),
        }

    pbo = pbo_score(is_sharpes, oos_sharpes)
    mean_oos_sharpe = sum(oos_sharpes) / max(len(oos_sharpes), 1)
    beats_bh_count = sum(1 for v in instruments.values() if v["beats_buy_and_hold_sharpe_oos"])

    return {
        "dataset_sha256": digest,
        "execution_eligible": False,
        "cost_model": {
            "spread_bps": costs.spread_bps,
            "fee_bps": costs.fee_bps,
            "slippage_bps": costs.slippage_bps,
            "impact_coef": costs.impact_coef,
        },
        "summary": {
            "instruments_evaluated": len(instruments),
            "mean_is_sharpe": round(sum(is_sharpes) / max(len(is_sharpes), 1), 4),
            "mean_oos_sharpe": round(mean_oos_sharpe, 4),
            "panel_pbo": round(pbo, 4),
            "beats_buy_and_hold_sharpe_oos_count": beats_bh_count,
            "limitations": [
                "Daily close-to-close factor signal with proxy constant volume (1M); real L2 depth/ADV required for live capacity",
                "Zero execution eligibility; research-only evaluation",
            ],
        },
        "instruments": instruments,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("artifacts/datasets/global_exchanges_pit.jsonl"))
    parser.add_argument("--output", type=Path, default=Path("artifacts/global_strategy_eval.json"))
    parser.add_argument("--fwd-days", type=int, default=5)
    args = parser.parse_args()
    rep = evaluate_strategies(args.dataset, fwd_days=args.fwd_days)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    print(json.dumps(rep["summary"], indent=2))


if __name__ == "__main__":
    main()
