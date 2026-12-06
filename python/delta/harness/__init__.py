"""DELTA Multi-Parallel Quant Harness: Researcher, Trader, Algo, and Dev Evaluation Suite."""

from __future__ import annotations

import time
from dataclasses import dataclass

from delta.config import EngineConfig, StrategyConfig
from delta.data import ValidatedMarketData
from delta.execution import PaperBrokerAdapter
from delta.harness.algo import (
    AlgoExecutionReport,
    AlgoStyle,
    ChildSlice,
    build_algo_schedule,
    execute_algo_schedule,
)
from delta.harness.orchestrator import (
    EffortTier,
    ModelCalibration,
    ModelFamily,
    ParallelSwarmPlan,
    SwarmHarness,
    TrackAssignment,
    TrackOutcome,
    calibrate_effort,
)
from delta.harness.parallel import ParallelQuantRunner, QuantTaskResult
from delta.harness.research import (
    AlphaCandidateScore,
    WalkForwardConfig,
    deflated_sharpe_ratio,
    run_parallel_alpha_sweep,
)


@dataclass(frozen=True, slots=True)
class QuantHarnessReport:
    elapsed_ms: float
    candidates_evaluated: int
    top_candidate: AlphaCandidateScore
    algo_reports: list[AlgoExecutionReport]


def run_full_quant_harness(
    market_data: ValidatedMarketData,
    *,
    candidates: list[StrategyConfig] | None = None,
    engine_config: EngineConfig | None = None,
    walk_forward: WalkForwardConfig | None = None,
    max_workers: int | None = None,
) -> QuantHarnessReport:
    """Run parallel walk-forward research sweep + parallel algo execution benchmarks."""
    t0 = time.perf_counter()
    eng_cfg = engine_config or EngineConfig()
    cand_list = candidates or [
        StrategyConfig(name="sma_crossover", fast_window=5, slow_window=20, target_qty=50.0),
        StrategyConfig(name="sma_crossover", fast_window=10, slow_window=30, target_qty=50.0),
        StrategyConfig(name="sma_crossover", fast_window=15, slow_window=45, target_qty=50.0),
        StrategyConfig(name="momentum_rsi", rsi_period=10, target_qty=50.0),
        StrategyConfig(name="momentum_rsi", rsi_period=14, target_qty=50.0),
    ]

    scores = run_parallel_alpha_sweep(
        market_data,
        cand_list,
        engine_config=eng_cfg,
        walk_forward=walk_forward,
        max_workers=max_workers,
    )

    # Parallel algo execution evaluation across TWAP, VWAP, POV, Almgren-Chriss
    horizon = min(40, len(market_data))
    ts_h = market_data.timestamps_ns[:horizon]
    px_h = market_data.closes[:horizon]
    vol_h = market_data.volumes[:horizon]
    styles: list[AlgoStyle] = ["twap", "vwap", "pov", "almgren_chriss"]

    def _run_algo(style: AlgoStyle) -> AlgoExecutionReport:
        broker = PaperBrokerAdapter(eng_cfg)
        return execute_algo_schedule(
            broker=broker,
            symbol="SPY",
            symbol_id=0,
            side="buy",
            style=style,
            total_qty=100.0,
            timestamps_ns=ts_h,
            market_prices=px_h,
            expected_volumes=vol_h,
        )

    runner = ParallelQuantRunner(max_workers=max_workers)
    algo_res = runner.map_tasks([(s, s) for s in styles], _run_algo)
    algo_reports = [r.value for r in algo_res if r.ok and r.value is not None]
    if len(algo_reports) != len(styles):
        errs = [r.error for r in algo_res if not r.ok]
        raise RuntimeError(f"Algo harness failed: {errs}")

    return QuantHarnessReport(
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        candidates_evaluated=len(scores),
        top_candidate=scores[0],
        algo_reports=algo_reports,
    )


__all__ = [
    "AlgoExecutionReport",
    "AlgoStyle",
    "AlphaCandidateScore",
    "ChildSlice",
    "EffortTier",
    "ModelCalibration",
    "ModelFamily",
    "ParallelQuantRunner",
    "ParallelSwarmPlan",
    "QuantHarnessReport",
    "QuantTaskResult",
    "SwarmHarness",
    "TrackAssignment",
    "TrackOutcome",
    "WalkForwardConfig",
    "build_algo_schedule",
    "calibrate_effort",
    "deflated_sharpe_ratio",
    "execute_algo_schedule",
    "run_full_quant_harness",
    "run_parallel_alpha_sweep",
]
