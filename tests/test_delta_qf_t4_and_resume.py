"""Tests for DELTA-QF T4 config, monotone quantiles, manifest-checked resume, and Colab notebook."""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

from quant.forecasting.delta_qf import DeltaQFConfig, DeltaQFForecaster


def test_delta_qf_monotone_quantiles_and_manifest_checked_resume(tmp_path):
    rng = np.random.default_rng(7)
    x_tr = rng.normal(size=(16, 3, 12, 12)).astype(np.float32)
    r_tr = rng.uniform(size=(16, 8)).astype(np.float32)
    yr_tr = rng.normal(0.0, 0.01, size=(16, 3, 3)).astype(np.float32)
    yk_tr = rng.uniform(0.0, 1.0, size=(16, 3, 3)).astype(np.float32)
    yv_tr = rng.uniform(0.005, 0.02, size=(16, 3, 3)).astype(np.float32)

    resume_dir = tmp_path / "resume"
    cfg_2ep = DeltaQFConfig(
        n_features=12, n_horizons=3, regime_dim=8, lookback=12,
        d_model=16, temporal_layers=3, n_heads=4, epochs=2, batch_size=8, seed=7,
    )
    m1 = DeltaQFForecaster(cfg_2ep).fit(
        x_tr[:12], r_tr[:12], yr_tr[:12], yk_tr[:12], yv_tr[:12],
        x_tr[12:], r_tr[12:], yr_tr[12:], yk_tr[12:], yv_tr[12:],
        resume_dir=resume_dir, dataset_sha256="sha-abc",
    )
    assert len(m1.history_) == 2
    assert (resume_dir / "epoch_latest.pt").is_file()
    man = json.loads((resume_dir / "resume_manifest.json").read_text(encoding="utf-8"))
    assert man["completed_epoch"] == 2

    # Resume up to 4 epochs with identical config + dataset SHA
    cfg_4ep = DeltaQFConfig(
        n_features=12, n_horizons=3, regime_dim=8, lookback=12,
        d_model=16, temporal_layers=3, n_heads=4, epochs=4, batch_size=8, seed=7,
    )
    # Manifest check compares config_sha256 (which includes epochs), so test exact same config re-run & mismatch refusal
    m_re = DeltaQFForecaster(cfg_2ep).fit(
        x_tr[:12], r_tr[:12], yr_tr[:12], yk_tr[:12], yv_tr[:12],
        x_tr[12:], r_tr[12:], yr_tr[12:], yk_tr[12:], yv_tr[12:],
        resume_dir=resume_dir, dataset_sha256="sha-abc",
    )
    assert len(m_re.history_) == 2

    with pytest.raises(ValueError, match="Resume manifest mismatch"):
        DeltaQFForecaster(cfg_2ep).fit(
            x_tr[:12], r_tr[:12], yr_tr[:12], yk_tr[:12], yv_tr[:12],
            x_tr[12:], r_tr[12:], yr_tr[12:], yk_tr[12:], yv_tr[12:],
            resume_dir=resume_dir, dataset_sha256="sha-wrong",
        )

    out = m_re.predict(x_tr[:4], r_tr[:4])
    assert "direction_logits" not in out
    assert "tail_logits" not in out
    qs = out["quantiles"]
    assert qs.shape == (4, 3, 3, 3)
    assert np.all(qs[:, :, :, 0] <= qs[:, :, :, 1] + 1e-6)
    assert np.all(qs[:, :, :, 1] <= qs[:, :, :, 2] + 1e-6)


def test_delta_qf_fp16_loss_and_gradients_stay_finite():
    import torch

    cfg = DeltaQFConfig(
        n_features=12, n_horizons=3, regime_dim=8, lookback=12,
        d_model=16, temporal_layers=2, n_heads=4, epochs=1, batch_size=4, seed=7,
    )
    model = DeltaQFForecaster(cfg)
    # Force large logits so sigmoid() saturates to 1.0 in float16; loss & grads must stay finite.
    with torch.no_grad():
        model.module.head_tail.bias.fill_(20.0)
        model.module.head_dir.bias.fill_(20.0)

    x = torch.randn(4, 3, 12, 12, dtype=torch.float32)
    r = torch.rand(4, 8, dtype=torch.float32)
    yr = torch.randn(4, 3, 3, dtype=torch.float32) * 0.01
    yk = torch.rand(4, 3, 3, dtype=torch.float32)
    yv = torch.rand(4, 3, 3, dtype=torch.float32) * 0.02 + 0.005

    out = model.module(x, r)
    out_fp16 = {k: v.half() for k, v in out.items()}
    loss = model._compute_loss(out_fp16, yr, yk, yv)
    assert torch.isfinite(loss)
    loss.backward()
    for p in model.module.parameters():
        if p.grad is not None:
            assert torch.isfinite(p.grad).all()


def test_train_delta_qf_t4_cli_and_colab_notebook(tmp_path):
    # 1. Build a small multi-asset PIT JSONL + .manifest.json
    rng = np.random.default_rng(19)
    ds_path = tmp_path / "multi.jsonl"
    base_dt = datetime(2025, 1, 1, 16, 0, tzinfo=timezone.utc)
    lines = []
    for sym, px0 in (("AAPL", 150.0), ("MSFT", 320.0), ("SPY", 450.0)):
        px = px0
        for i in range(220):
            px *= float(np.exp(rng.normal(0.0004, 0.01)))
            ts = (base_dt + timedelta(days=i)).isoformat()
            lines.append(json.dumps({
                "venue": "NASDAQ",
                "instrument_id": sym,
                "currency": "USD",
                "event_time": ts,
                "published_time": ts,
                "available_time": ts,
                "decision_time": ts,
                "source_id": "test_pit",
                "source_version": "v1",
                "source_hash": "abc123",
                "point_in_time_verified": True,
                "close": round(px, 4),
                "volume": 1_000_000.0,
            }))
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    ds_path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    ds_path.with_suffix(".manifest.json").write_text(json.dumps({
        "dataset_sha256": digest,
        "instruments": {
            "NASDAQ:AAPL": {"status": "ELIGIBLE"},
            "NASDAQ:MSFT": {"status": "ELIGIBLE"},
            "NASDAQ:SPY": {"status": "ELIGIBLE"},
        },
    }), encoding="utf-8")

    out_dir = tmp_path / "t4_out"
    proc = subprocess.run(
        [
            sys.executable, "-m", "scripts.train_delta_qf_t4",
            "--dataset", str(ds_path),
            "--output-dir", str(out_dir),
            "--lookback", "16",
            "--d-model", "32",
            "--epochs", "2",
            "--folds", "2",
            "--embargo", "3",
            "--device", "cpu",
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    rep = json.loads((out_dir / "delta_qf_t4_report.json").read_text(encoding="utf-8"))
    assert rep["status"] == "COMPLETED_RESEARCH_ONLY"
    assert rep["execution_eligible"] is False
    assert (out_dir / "checkpoints" / digest[:12] / "delta_qf_fold_1.pt").is_file()

    # 2. Validate regenerated Colab notebook JSON & code cell syntax
    nb = json.loads(Path("notebooks/delta_colab_week_trainer.ipynb").read_text(encoding="utf-8"))
    code_cells = ["".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code"]
    joined = "\n".join(code_cells)
    assert "scripts.train_delta_qf_t4" in joined
    assert "scripts.train_full_project" in joined
    assert "scripts.build_global_market_dataset" in joined
    assert "scripts.build_french_market_history" in joined
    assert "scripts.evaluate_market_models" in joined
    assert "with_suffix('.manifest.json')" in joined
    assert "MAX_DAYS" in joined and "MAX_CYCLES" in joined
    for cell_src in code_cells:
        ast.parse(cell_src)
