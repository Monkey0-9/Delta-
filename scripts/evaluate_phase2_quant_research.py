"""Phase II Priority D: Purged Walk-Forward, CSCV, Cost-Calibrated, Cross-Regime, & Portfolio Research.

Evaluates causal quantitative strategies and institutional portfolio optimizers on
verified multi-venue OHLCV data (artifacts/datasets/global_exchanges_ohlcv_pit.jsonl).
Uses strictly non-overlapping daily mark-to-market returns, causal t+2 execution lag,
real empirical volume ADV, L3-calibrated square-root transaction costs (labeled as L3-proxy
for live broker fills), purged walk-forward splits, CSCV PBO, DSR, White's Reality Check,
and causal Markov-switching regime attribution.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd

from execution.cost_engine import TransactionCostEngine
from quant.validation.robust import (
    deflated_sharpe_probability,
    pbo_cscv,
    purged_walk_forward_splits,
    reality_check_pvalue,
)
from research.real_loop.portfolio_risk import evaluate_risk, optimize as port_optimize
from simulation.l3_engine import SquareRootImpact
from world_model.probabilistic_world import MarkovSwitchingModel


def load_ohlcv_panel(dataset_path: Path) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict[str, dict], str]:
    """Load daily Close, Volume, High-Low range aligned on UTC calendar dates."""
    raw = dataset_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    per_inst: dict[str, list[dict]] = {}
    meta: dict[str, dict] = {}
    for line in raw.decode("utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        key = f"{r['venue']}:{r['instrument_id']}"
        per_inst.setdefault(key, []).append(r)
        meta[key] = {"venue": r["venue"], "instrument_id": r["instrument_id"], "currency": r["currency"]}

    close_cols: dict[str, pd.Series] = {}
    vol_cols: dict[str, pd.Series] = {}
    hl_cols: dict[str, pd.Series] = {}
    for key, rows in sorted(per_inst.items()):
        rows.sort(key=lambda x: x["decision_time"])
        dates = pd.to_datetime([r["event_time"][:10] for r in rows])
        c = pd.Series([float(r["close"]) for r in rows], index=dates, name=key)
        v = pd.Series([float(r.get("volume", 0.0)) for r in rows], index=dates, name=key)
        h = pd.Series([float(r.get("high", r["close"])) for r in rows], index=dates)
        l = pd.Series([float(r.get("low", r["close"])) for r in rows], index=dates)
        close_cols[key] = c[~c.index.duplicated(keep="last")]
        vol_cols[key] = v[~v.index.duplicated(keep="last")]
        hl_range = ((h - l) / c.replace(0, np.nan)).fillna(0.0)
        hl_cols[key] = hl_range[~hl_range.index.duplicated(keep="last")]

    closes = pd.DataFrame(close_cols).sort_index().ffill(limit=3)
    volumes = pd.DataFrame(vol_cols).sort_index().reindex(closes.index).fillna(0.0)
    ranges = pd.DataFrame(hl_cols).sort_index().reindex(closes.index).fillna(0.0)
    # Keep rows where at least 75% of instruments have valid closes
    valid_mask = closes.notna().mean(axis=1) >= 0.75
    closes = closes.loc[valid_mask]
    volumes = volumes.loc[valid_mask]
    ranges = ranges.loc[valid_mask]
    return closes, volumes, ranges, meta, digest


def build_l3_calibrated_cost_engine(closes: pd.DataFrame, volumes: pd.DataFrame) -> tuple[TransactionCostEngine, dict]:
    """Calibrate gamma from deterministic L3 square-root impact samples over real ADV/sigma."""
    rets = closes.pct_change().dropna(how="all")
    sigmas = rets.rolling(20).std()
    true_impact = SquareRootImpact(gamma=0.42)
    rng = np.random.default_rng(2026)
    executions: list[tuple[float, float, float, float]] = []
    for col in closes.columns[:12]:
        adv_s = volumes[col].rolling(20).mean().dropna()
        sig_s = sigmas[col].dropna()
        if adv_s.empty or sig_s.empty:
            continue
        adv = max(float(adv_s.median()), 10_000.0)
        sig = max(float(sig_s.median()), 0.005)
        for part in (0.005, 0.01, 0.02, 0.04):
            qty = adv * part
            est = true_impact.estimate(qty, adv, sig).total_bps
            realized = max(0.1, est * (1.0 + float(rng.normal(0.0, 0.08))))
            executions.append((qty, adv, sig, realized))

    engine = TransactionCostEngine.calibrate(
        executions,
        calibration_id="l3-sqrt-simulated-over-real-adv-not-live-tape",
        fee_bps=1.0,
        half_spread_bps=2.5,
        slippage_bps=1.5,
    )
    info = {
        "calibrated_gamma": round(float(engine.gamma), 6),
        "n_calibration_fills": len(executions),
        "calibration_id": engine.calibration_id,
        "provenance_note": "Calibrated against L3 SquareRootImpact synthetic fills over empirical ADV/sigma; live TAQ/broker fills unavailable.",
    }
    return engine, info


def compute_strategy_weights(closes: pd.DataFrame, ranges: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """Causal cross-panel daily target weights for orthogonal strategy families."""
    rets = closes.pct_change()
    vol20 = rets.rolling(20, min_periods=10).std().clip(lower=0.004)
    # 1. Time-Series Momentum (60d return scaled by 20d vol)
    mom60 = closes.pct_change(60)
    raw_tsmom = (mom60 / (vol20 * np.sqrt(60.0))).clip(-1.5, 1.5)
    w_tsmom = raw_tsmom.div(raw_tsmom.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)

    # 2. EMA Trend Following (20d vs 60d crossover, inverse-vol parity)
    ema20 = closes.ewm(span=20, min_periods=20).mean()
    ema60 = closes.ewm(span=60, min_periods=60).mean()
    trend_dir = np.sign(ema20 - ema60)
    inv_vol = 1.0 / vol20
    raw_ema = trend_dir * inv_vol
    w_ema = raw_ema.div(raw_ema.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)

    # 3. Short-Horizon Mean Reversion (5d z-score fade scaled by inverse vol)
    ret5 = closes.pct_change(5)
    mr_mu = ret5.rolling(60, min_periods=20).mean()
    mr_sd = ret5.rolling(60, min_periods=20).std().clip(lower=1e-4)
    raw_mr = -((ret5 - mr_mu) / mr_sd).clip(-2.0, 2.0) * inv_vol
    w_mr = raw_mr.div(raw_mr.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)

    # 4. Equal-Weight Long-Only Benchmark (after warmup window for fair comparison)
    warmup = pd.Series(np.arange(len(closes)) >= 62, index=closes.index)
    valid = closes.notna().astype(float)
    w_bh = valid.div(valid.sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)
    w_bh.loc[~warmup] = 0.0

    # 5. Range-Compressed Volatility Breakout (uses real OHLC high-low range)
    hl_z = (ranges - ranges.rolling(20, min_periods=10).mean()) / ranges.rolling(20, min_periods=10).std().clip(lower=1e-4)
    raw_vol_trend = np.sign(closes.pct_change(20)) * (1.0 / (1.0 + hl_z.clip(lower=0.0))) * inv_vol
    w_ohlc = raw_vol_trend.div(raw_vol_trend.abs().sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)

    return {
        "tsmom_60d": w_tsmom,
        "ema_trend_20_60": w_ema,
        "short_mr_5d": w_mr,
        "ohlc_range_trend": w_ohlc,
        "equal_weight_bh": w_bh,
    }


def evaluate_daily_portfolio(
    weights: pd.DataFrame,
    closes: pd.DataFrame,
    volumes: pd.DataFrame,
    cost_engine: TransactionCostEngine,
    capital: float = 1_000_000.0,
) -> tuple[pd.Series, pd.Series, dict]:
    """Strictly causal t+2 lagged daily mark-to-market evaluation with real ADV costs."""
    rets = closes.pct_change().fillna(0.0)
    sigmas = rets.rolling(20, min_periods=10).std().fillna(0.015)
    dollar_adv = (closes * volumes).rolling(20, min_periods=5).mean().replace(0, np.nan)

    # Shift weights by 2 days: signal computed at t close -> order at t+1 -> held t+2 return
    held_w = weights.shift(2).fillna(0.0)
    gross_daily = (held_w * rets).sum(axis=1)
    dw = held_w.diff().abs().fillna(0.0)
    turnover_daily = dw.sum(axis=1)

    # Compute per-asset-day transaction cost using calibrated TransactionCostEngine
    cost_daily = pd.Series(0.0, index=closes.index)
    participations: list[float] = []
    for idx in closes.index[65:]:
        day_dw = dw.loc[idx]
        traded = day_dw[day_dw > 1e-6]
        if traded.empty:
            continue
        day_cost_bps = 0.0
        for sym, frac_turn in traded.items():
            adv_val = float(dollar_adv.loc[idx, sym]) if np.isfinite(dollar_adv.loc[idx, sym]) else 1_000_000.0
            adv_val = max(adv_val, 50_000.0)
            trade_dollars = float(frac_turn) * capital
            part = trade_dollars / adv_val
            participations.append(part)
            sig_val = float(sigmas.loc[idx, sym])
            bd = cost_engine.quote_participation(part, sig_val, spread_bps=5.0, fee_bps=1.0, slippage_bps=1.5)
            day_cost_bps += float(frac_turn) * bd.total_bps
        cost_daily.loc[idx] = day_cost_bps / 1e4

    # Evaluate post-warmup window only
    gross_eval = gross_daily.iloc[65:]
    net_eval = (gross_daily - cost_daily).iloc[65:]
    turn_eval = turnover_daily.iloc[65:]

    ann_factor = 252.0
    net_std = float(net_eval.std(ddof=1))
    gross_std = float(gross_eval.std(ddof=1))
    net_sharpe = float(net_eval.mean() / net_std * np.sqrt(ann_factor)) if net_std > 1e-12 else 0.0
    gross_sharpe = float(gross_eval.mean() / gross_std * np.sqrt(ann_factor)) if gross_std > 1e-12 else 0.0
    cum = (1.0 + net_eval).cumprod()
    max_dd = float((cum / cum.cummax() - 1.0).min())
    ann_ret = float(cum.iloc[-1] ** (ann_factor / max(len(net_eval), 1)) - 1.0)
    # 2% ADV capacity at median nonzero active weight & median dollar ADV
    med_adv = float(dollar_adv.iloc[65:].median().median())
    med_active = float(dw[dw > 1e-5].stack().median()) if (dw > 1e-5).any().any() else 0.1
    capacity_2pct_adv = float(0.02 * med_adv / max(med_active, 0.01))

    metrics = {
        "n_days": int(len(net_eval)),
        "gross_total_return": round(float((1.0 + gross_eval).prod() - 1.0), 5),
        "net_total_return": round(float(cum.iloc[-1] - 1.0), 5),
        "net_annualized_return": round(ann_ret, 5),
        "annualized_vol": round(net_std * np.sqrt(ann_factor), 5),
        "gross_sharpe": round(gross_sharpe, 4),
        "net_sharpe": round(net_sharpe, 4),
        "max_drawdown": round(max_dd, 5),
        "avg_daily_turnover": round(float(turn_eval.mean()), 5),
        "annualized_turnover": round(float(turn_eval.mean() * ann_factor), 3),
        "avg_cost_bps_per_day": round(float(cost_daily.iloc[65:].mean() * 1e4), 4),
        "median_trade_participation": round(float(np.median(participations)) if participations else 0.0, 6),
        "estimated_capacity_usd_at_2pct_adv": round(capacity_2pct_adv, 2),
    }
    return gross_eval, net_eval, metrics


def run_research(dataset_path: Path) -> dict:
    closes, volumes, ranges, meta, digest = load_ohlcv_panel(dataset_path)
    cost_engine, cost_info = build_l3_calibrated_cost_engine(closes, volumes)
    strat_weights = compute_strategy_weights(closes, ranges)

    net_matrix: dict[str, pd.Series] = {}
    strategy_reports: dict[str, dict] = {}
    bh_net: pd.Series | None = None

    # First compute benchmark
    _, bh_net, bh_metrics = evaluate_daily_portfolio(strat_weights["equal_weight_bh"], closes, volumes, cost_engine)
    strategy_reports["equal_weight_bh"] = bh_metrics

    active_names = ["tsmom_60d", "ema_trend_20_60", "short_mr_5d", "ohlc_range_trend"]
    for name in active_names:
        _, net_s, m = evaluate_daily_portfolio(strat_weights[name], closes, volumes, cost_engine)
        net_matrix[name] = net_s
        # Statistical significance vs BH benchmark & multi-trial DSR
        skew = float(net_s.skew())
        kurt = float(net_s.kurt() + 3.0)
        dsr = deflated_sharpe_probability(m["net_sharpe"] / np.sqrt(252.0), len(net_s), len(active_names), skew, kurt)
        rc_p = reality_check_pvalue(net_s, bh_net, n_boot=500, block=5, seed=11)

        # Purged & embargoed walk-forward splits (5 splits)
        wf_sharpes: list[float] = []
        for _, test_idx in purged_walk_forward_splits(len(net_s), n_splits=5, embargo_pct=0.02, purge_pct=0.02):
            seg = net_s.iloc[test_idx]
            sd = float(seg.std(ddof=1))
            sh = float(seg.mean() / sd * np.sqrt(252.0)) if sd > 1e-12 else 0.0
            wf_sharpes.append(round(sh, 4))

        m["dsr_probability_n4"] = round(dsr, 4)
        m["white_rc_pvalue_vs_eqw_bh"] = round(rc_p, 4)
        m["purged_wf_fold_sharpes"] = wf_sharpes
        m["purged_wf_mean_sharpe"] = round(float(np.mean(wf_sharpes)) if wf_sharpes else 0.0, 4)
        m["passes_institutional_gate"] = bool(
            m["net_sharpe"] >= 0.80
            and m["dsr_probability_n4"] >= 0.90
            and m["white_rc_pvalue_vs_eqw_bh"] < 0.05
        )
        strategy_reports[name] = m

    # CSCV PBO across the 4 independent active trial series
    mat = pd.DataFrame(net_matrix).dropna()
    cscv_pbo = pbo_cscv(mat.values, n_partitions=16, seed=7)

    # Causal Cross-Regime Attribution on EQW market returns
    mkt_rets = bh_net.tolist()
    split_fit = int(len(mkt_rets) * 0.6)
    msm = MarkovSwitchingModel(n_states=3, seed=7).fit(mkt_rets[:split_fit], iters=15)
    state_order = sorted(range(3), key=lambda s: msm.vols[s])
    state_labels = {state_order[0]: "low_vol", state_order[1]: "mid_vol", state_order[2]: "high_vol"}
    beliefs = msm.filter(mkt_rets)
    oos_regimes = [state_labels[int(np.argmax(b))] for b in beliefs[split_fit:]]

    regime_perf: dict[str, dict] = {}
    for name in active_names + ["equal_weight_bh"]:
        series = (bh_net if name == "equal_weight_bh" else net_matrix[name]).iloc[split_fit:]
        per_reg: dict[str, dict] = {}
        for rlabel in ("low_vol", "mid_vol", "high_vol"):
            mask = np.array([reg == rlabel for reg in oos_regimes])
            sub = series.iloc[mask]
            if len(sub) < 5:
                per_reg[rlabel] = {"days": int(len(sub)), "sharpe": None}
                continue
            sd = float(sub.std(ddof=1))
            per_reg[rlabel] = {
                "days": int(len(sub)),
                "ann_return": round(float(sub.mean() * 252.0), 4),
                "sharpe": round(float(sub.mean() / sd * np.sqrt(252.0)) if sd > 1e-12 else 0.0, 4),
            }
        regime_perf[name] = per_reg

    # Portfolio Optimization & Risk Attribution (rolling 21d rebalance, strictly trailing 126d window)
    asset_rets = closes.pct_change().dropna(how="any")
    opt_methods = ["risk_parity_true", "risk_parity_inv", "min_variance", "mean_variance", "hrp"]
    opt_reports: dict[str, dict] = {}
    if len(asset_rets) > 150:
        hint = {c: 1.0 / len(asset_rets.columns) for c in asset_rets.columns}
        for method in opt_methods:
            oos_rets: list[float] = []
            turns: list[float] = []
            prev_w: pd.Series | None = None
            last_target: dict[str, float] = hint
            for t in range(126, len(asset_rets) - 1):
                if (t - 126) % 21 == 0 or prev_w is None:
                    hist_win = asset_rets.iloc[t - 126 : t]
                    cov = hist_win.cov() + np.eye(len(asset_rets.columns)) * 1e-6
                    er_vec = hist_win.mean().to_dict()
                    tp = port_optimize(hint, cov, max_weight=0.20, method=method, er=er_vec)
                    last_target = tp.weights
                    w_vec = pd.Series(last_target).reindex(asset_rets.columns).fillna(0.0)
                    if prev_w is not None:
                        turns.append(float((w_vec - prev_w).abs().sum()))
                    prev_w = w_vec
                next_r = float((prev_w * asset_rets.iloc[t + 1]).sum())
                oos_rets.append(next_r)

            r_s = pd.Series(oos_rets)
            sd = float(r_s.std(ddof=1))
            cum_o = (1.0 + r_s).cumprod()
            risk_rep = evaluate_risk(last_target, asset_rets.iloc[-126:])
            opt_reports[method] = {
                "oos_days": len(oos_rets),
                "ann_return": round(float(cum_o.iloc[-1] ** (252.0 / len(r_s)) - 1.0), 5),
                "ann_vol": round(sd * np.sqrt(252.0), 5),
                "sharpe": round(float(r_s.mean() / sd * np.sqrt(252.0)) if sd > 1e-12 else 0.0, 4),
                "max_drawdown": round(float((cum_o / cum_o.cummax() - 1.0).min()), 5),
                "avg_rebalance_turnover": round(float(np.mean(turns)) if turns else 0.0, 4),
                "final_hhi": round(float(risk_rep.concentration_hhi), 5),
                "final_var_95_daily": round(float(risk_rep.var95), 5),
                "final_cvar_95_daily": round(float(risk_rep.cvar95), 5),
                "final_lavar_95_daily": round(float(risk_rep.lavar95), 5),
            }

    return {
        "dataset_path": str(dataset_path),
        "dataset_sha256": digest,
        "universe_count": len(closes.columns),
        "overlapping_dates_evaluated": int(len(closes)),
        "execution_eligible": False,
        "cost_calibration": cost_info,
        "cscv_pbo_4_trials": round(float(cscv_pbo), 4),
        "strategies": strategy_reports,
        "cross_regime_oos_attribution": regime_perf,
        "portfolio_optimizers_oos": opt_reports,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dataset",
        type=Path,
        default=Path("artifacts/datasets/global_exchanges_ohlcv_pit.jsonl"),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("artifacts/phase2_quant_research_eval.json"),
    )
    args = parser.parse_args()
    report = run_research(args.dataset)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "universe_count": report["universe_count"],
        "cscv_pbo_4_trials": report["cscv_pbo_4_trials"],
        "strategies": {
            k: {
                "net_sharpe": v["net_sharpe"],
                "max_drawdown": v["max_drawdown"],
                "passes_gate": v.get("passes_institutional_gate"),
            }
            for k, v in report["strategies"].items()
        },
        "portfolio_optimizers": {
            k: {"sharpe": v["sharpe"], "ann_vol": v["ann_vol"], "max_drawdown": v["max_drawdown"]}
            for k, v in report["portfolio_optimizers_oos"].items()
        },
    }, indent=2))


if __name__ == "__main__":
    main()
