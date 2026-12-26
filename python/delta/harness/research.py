"""Parallel walk-forward research sweep with strict embargo and Deflated Sharpe Ratio (DSR)."""

from __future__ import annotations

import math
from dataclasses import dataclass

import delta_py
import numpy as np

from delta.analytics import compute_performance_metrics
from delta.config import EngineConfig, StrategyConfig
from delta.data import ValidatedMarketData
from delta.harness.parallel import ParallelQuantRunner
from delta.strategy import MomentumRsiStrategy, SmaCrossoverStrategy


@dataclass(frozen=True, slots=True)
class WalkForwardConfig:
    train_bars: int = 300
    test_bars: int = 100
    embargo_bars: int = 5


@dataclass(frozen=True, slots=True)
class AlphaCandidateScore:
    strategy_name: str
    params_label: str
    oos_sharpe: float
    deflated_sharpe: float
    oos_return: float
    max_drawdown: float
    total_fills: int
    folds_evaluated: int
    passed_gate: bool


def deflated_sharpe_ratio(
    observed_sharpe: float,
    n_trials: int,
    n_obs: int,
    skew: float = 0.0,
    kurtosis: float = 3.0,
    *,
    annualized: bool = True,
    periods_per_year: float = 252.0,
) -> float:
    """Compute probabilistic Deflated Sharpe Ratio (Bailey & López de Prado) in [0, 1]."""
    if n_obs <= 2 or n_trials < 1 or not math.isfinite(observed_sharpe):
        return 0.0

    sr_bar = observed_sharpe / math.sqrt(periods_per_year) if annualized else observed_sharpe

    # Expected maximum per-bar Sharpe across N independent trials under normal null
    if n_trials == 1:
        sr_benchmark = 0.0
    else:
        euler_gamma = 0.5772156649015329
        z1 = _norm_ppf(1.0 - 1.0 / n_trials)
        z2 = _norm_ppf(1.0 - 1.0 / (n_trials * math.e))
        sr_benchmark = ((1.0 - euler_gamma) * z1 + euler_gamma * z2) / math.sqrt(max(float(n_obs - 1), 1.0))

    denom_inner = 1.0 - skew * sr_bar + ((kurtosis - 1.0) / 4.0) * (sr_bar ** 2)
    denom = math.sqrt(max(denom_inner / max(float(n_obs - 1), 1.0), 1e-12))
    z_stat = (sr_bar - sr_benchmark) / denom
    return 0.5 * (1.0 + math.erf(z_stat / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam-style rational approximation for standard normal inverse CDF."""
    p = min(max(p, 1e-12), 1.0 - 1e-12)
    if p < 0.5:
        t = math.sqrt(-2.0 * math.log(p))
        sign = -1.0
    else:
        t = math.sqrt(-2.0 * math.log(1.0 - p))
        sign = 1.0
    c0, c1, c2 = 2.515517, 0.802853, 0.010328
    d1, d2, d3 = 1.432788, 0.189269, 0.001308
    num = c0 + c1 * t + c2 * (t * t)
    den = 1.0 + d1 * t + d2 * (t * t) + d3 * (t * t * t)
    return sign * (t - num / den)


def _evaluate_candidate_wf(
    args: tuple[
        StrategyConfig,
        ValidatedMarketData,
        EngineConfig,
        WalkForwardConfig,
        int,
    ],
) -> AlphaCandidateScore:
    cfg, mkt, eng_cfg, wf, n_trials = args
    if cfg.name == "momentum_rsi":
        strat = MomentumRsiStrategy(rsi_period=cfg.rsi_period, target_qty=cfg.target_qty)
        label = f"rsi={cfg.rsi_period},qty={cfg.target_qty:.0f}"
    else:
        strat = SmaCrossoverStrategy(
            fast_window=cfg.fast_window,
            slow_window=cfg.slow_window,
            target_qty=cfg.target_qty,
        )
        label = f"fast={cfg.fast_window},slow={cfg.slow_window},qty={cfg.target_qty:.0f}"

    n = len(mkt)
    fold_sharpes: list[float] = []
    fold_returns: list[float] = []
    max_dd = 0.0
    total_fills = 0
    total_oos_bars = 0

    start = 0
    while start + wf.train_bars + wf.embargo_bars + wf.test_bars <= n:
        oos_start = start + wf.train_bars + wf.embargo_bars
        oos_end = oos_start + wf.test_bars

        # Causal signal generation up to oos_end, evaluated strictly on OOS slice
        all_targets = strat.generate_target_positions(mkt.closes[:oos_end])
        ts_oos = mkt.timestamps_ns[oos_start:oos_end]
        px_oos = mkt.closes[oos_start:oos_end]
        tgt_oos = all_targets[oos_start:oos_end]

        eq_curve, _, total_fees, total_slip, fills, _ = delta_py.run_signal_backtest(
            ts_oos,
            px_oos,
            tgt_oos,
            eng_cfg.initial_cash,
            eng_cfg.fee_bps,
            eng_cfg.slippage_bps,
            eng_cfg.risk.max_position_qty,
            eng_cfg.risk.max_order_notional,
            eng_cfg.risk.max_gross_exposure,
            eng_cfg.risk.max_drawdown_bps,
        )
        metrics = compute_performance_metrics(
            eq_curve,
            total_fees=total_fees,
            total_slippage=total_slip,
            fill_count=fills,
        )
        fold_sharpes.append(metrics.sharpe)
        fold_returns.append(metrics.total_return)
        max_dd = max(max_dd, metrics.max_drawdown)
        total_fills += fills
        total_oos_bars += wf.test_bars
        start += wf.test_bars

    mean_sharpe = float(np.mean(fold_sharpes)) if fold_sharpes else 0.0
    comp_ret = float(np.prod([1.0 + r for r in fold_returns]) - 1.0) if fold_returns else 0.0
    dsr = deflated_sharpe_ratio(mean_sharpe, n_trials=n_trials, n_obs=max(total_oos_bars, 3))
    passed = bool(fold_sharpes and dsr >= 0.50 and max_dd < 0.25)

    return AlphaCandidateScore(
        strategy_name=cfg.name,
        params_label=label,
        oos_sharpe=mean_sharpe,
        deflated_sharpe=dsr,
        oos_return=comp_ret,
        max_drawdown=max_dd,
        total_fills=total_fills,
        folds_evaluated=len(fold_sharpes),
        passed_gate=passed,
    )


def run_parallel_alpha_sweep(
    market_data: ValidatedMarketData,
    candidates: list[StrategyConfig],
    *,
    engine_config: EngineConfig | None = None,
    walk_forward: WalkForwardConfig | None = None,
    max_workers: int | None = None,
) -> list[AlphaCandidateScore]:
    """Evaluate candidate strategy configs in parallel across walk-forward OOS folds."""
    eng_cfg = engine_config or EngineConfig()
    wf = walk_forward or WalkForwardConfig()
    n_trials = max(1, len(candidates))

    runner = ParallelQuantRunner(max_workers=max_workers)
    tasks = [
        (f"{c.name}:{idx}", (c, market_data, eng_cfg, wf, n_trials))
        for idx, c in enumerate(candidates)
    ]
    raw_results = runner.map_tasks(tasks, _evaluate_candidate_wf)

    scores: list[AlphaCandidateScore] = []
    for res in raw_results:
        if not res.ok or res.value is None:
            raise RuntimeError(f"Alpha sweep task {res.task_id} failed: {res.error}")
        scores.append(res.value)

    scores.sort(key=lambda s: (s.deflated_sharpe, s.oos_sharpe), reverse=True)
    return scores


def run_harsh_neural_and_regime_harness(
    closes: np.ndarray,
    *,
    folds: int = 3,
    lookback: int = 20,
    gap: int = 5,
    epochs: int = 12,
    jump_penalty: float = 25.0,
    seed: int = 7,
    device: str = "cpu",
) -> dict:
    """Unified harsh research harness: StudentTHMM + StatisticalJumpModel + MertonJumpDiffusion + harsh neural WF."""
    from finance_model.evaluation.neural_walk_forward import harsh_evaluate_series
    from world_model.probabilistic_world import (
        MarkovSwitchingModel,
        MertonJumpDiffusion,
        StatisticalJumpModel,
        StudentTHMM,
    )

    arr = np.asarray(closes, dtype=np.float64)
    rets = np.diff(np.log(arr)).tolist()
    split = int(len(rets) * 0.7)
    train_r, test_r = rets[:split], rets[split:]

    gauss_hmm = MarkovSwitchingModel(n_states=3, seed=seed).fit(train_r, iters=15)
    t_hmm = StudentTHMM(n_states=3, df=5.0, seed=seed).fit(train_r, iters=20)
    sjm = StatisticalJumpModel(n_states=3, jump_penalty=jump_penalty).fit(train_r, iters=15)
    mjd = MertonJumpDiffusion().fit(train_r, iters=20)

    gauss_belief = gauss_hmm.filter(train_r)[-1]
    t_belief = t_hmm.filter(train_r)[-1]
    sjm_labels = sjm.predict_online(test_r)
    sjm_jumps = sum(1 for i in range(1, len(sjm_labels)) if sjm_labels[i] != sjm_labels[i - 1])

    neural_report = harsh_evaluate_series(
        arr, folds=folds, lookback=lookback, gap=gap, epochs=epochs, seed=seed, device=device
    )

    return {
        "regime_and_jump_models": {
            "gaussian_hmm_oos_ll": round(gauss_hmm.log_likelihood(test_r, initial_belief=gauss_belief), 4),
            "student_t_hmm_oos_ll": round(t_hmm.log_likelihood(test_r, initial_belief=t_belief), 4),
            "merton_jump_diffusion_oos_ll": round(mjd.log_likelihood(test_r), 4),
            "merton_jump_intensity": round(mjd.jump_intensity, 4),
            "statistical_jump_model_test_jumps": sjm_jumps,
            "statistical_jump_model_test_bars": len(sjm_labels),
        },
        "neural_walk_forward": neural_report,
        "execution_eligible": False,
    }


__all__ = [
    "AlphaCandidateScore",
    "WalkForwardConfig",
    "deflated_sharpe_ratio",
    "run_harsh_neural_and_regime_harness",
    "run_parallel_alpha_sweep",
]
