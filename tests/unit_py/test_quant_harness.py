"""Tests for the multi-parallel quant harness (research sweep, DSR, algo execution, CLI)."""

from __future__ import annotations

import pytest
from delta.cli import app
from delta.data import generate_synthetic_ohlcv
from delta.harness import (
    ParallelQuantRunner,
    WalkForwardConfig,
    deflated_sharpe_ratio,
    run_full_quant_harness,
)
from typer.testing import CliRunner


def test_parallel_runner_preserves_order_and_isolates_errors():
    runner = ParallelQuantRunner(max_workers=4)

    def _job(x: int) -> int:
        if x == 2:
            raise ValueError("boom")
        return x * x

    res = runner.map_tasks([(f"t{i}", i) for i in range(5)], _job)
    assert [r.task_id for r in res] == ["t0", "t1", "t2", "t3", "t4"]
    assert res[0].ok and res[0].value == 0
    assert res[1].ok and res[1].value == 1
    assert not res[2].ok and "ValueError: boom" in (res[2].error or "")
    assert res[3].ok and res[3].value == 9
    assert res[4].ok and res[4].value == 16


def test_deflated_sharpe_penalizes_multiple_trials():
    dsr_1 = deflated_sharpe_ratio(1.5, n_trials=1, n_obs=252)
    dsr_100 = deflated_sharpe_ratio(1.5, n_trials=100, n_obs=252)
    assert dsr_1 > dsr_100
    assert 0.0 <= dsr_100 <= 1.0


def test_full_quant_harness_and_cli():
    mkt = generate_synthetic_ohlcv(n_bars=700, seed=42)
    report = run_full_quant_harness(
        mkt,
        walk_forward=WalkForwardConfig(train_bars=250, test_bars=100, embargo_bars=5),
        max_workers=4,
    )
    assert report.candidates_evaluated == 5
    assert report.top_candidate.folds_evaluated >= 3
    assert len(report.algo_reports) == 4
    for ar in report.algo_reports:
        assert ar.filled_qty == pytest.approx(100.0, abs=1e-4)
        assert ar.child_fills > 0

    runner = CliRunner()
    res = runner.invoke(app, ["harness", "--bars", "700", "--workers", "4"])
    assert res.exit_code == 0, res.output


def test_swarm_harness_disjoint_ownership_and_calibration():
    from delta.harness import ParallelSwarmPlan, SwarmHarness, TrackAssignment

    bad_plan = ParallelSwarmPlan(
        name="overlap",
        tracks=[
            TrackAssignment("A", "Rust Core", ("core_rs/delta_engine",)),
            TrackAssignment("B", "Engine Patch", ("core_rs/delta_engine/src/lib.rs",)),
        ],
    )
    with pytest.raises(ValueError, match="Ownership conflict"):
        bad_plan.validate_disjoint_ownership()

    plan = ParallelSwarmPlan(
        name="clean",
        tracks=[
            TrackAssignment("A", "Rust Core", ("core_rs/",), criticality="critical"),
            TrackAssignment("B", "Quant Research", ("python/delta/strategy/",), criticality="standard"),
            TrackAssignment("C", "Lint", ("tests/unit_py/",), criticality="routine"),
        ],
    )
    harness = SwarmHarness(model="claude_opus_5_5", max_workers=3)
    outcomes = harness.run_plan(
        plan,
        {
            "A": lambda t, c: f"{t.track_id}:{c.effort}",
            "B": lambda t, c: f"{t.track_id}:{c.effort}",
            "C": lambda t, c: f"{t.track_id}:{c.effort}",
        },
    )
    assert [o.summary for o in outcomes] == ["A:max", "B:medium", "C:low"]
    assert all(o.ok for o in outcomes)
