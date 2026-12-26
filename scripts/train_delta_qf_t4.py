"""Train and evaluate DELTA-QF on NVIDIA T4 / CUDA or CPU with manifest-checked resume.

Default T4 configuration:
  - 64-bar observation window, 128-dim feature embedding
  - 3 temporal Patch Transformer layers, 4 attention heads, 4 regime-conditioned experts
  - FP16 mixed precision (CUDA AMP + GradScaler), AdamW (lr=0.0003, weight_decay=0.001)
  - Batch size 8, max 20 epochs per fold, 2 purged walk-forward folds, patience 5
  - Per-epoch checkpointing with manifest-checked interrupted training recovery

Strictly research-only (`execution_eligible = False`, `promotion_eligible = False`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "python") not in sys.path:
    sys.path.insert(0, str(_ROOT / "python"))

import numpy as np

from finance_model.evaluation.delta_qf_runner import run_delta_qf_benchmark
from finance_model.evaluation.global_forecasters import load_market_histories


def _align_multi_asset_series(
    dataset_path: Path,
    *,
    min_assets: int = 2,
    max_assets: int = 32,
    min_bars: int = 120,
) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray], str]:
    """Load PIT histories, enforce manifest check if present, and align common UTC dates."""
    from datetime import datetime, timezone

    groups, digest = load_market_histories(dataset_path)
    manifest_path = dataset_path.with_suffix(".manifest.json")
    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("dataset_sha256") != digest:
            raise ValueError(f"Dataset manifest hash mismatch for {dataset_path}")

    # Filter out quarantined instruments and short series; index by UTC calendar date
    eligible: dict[str, dict[str, tuple[float, float]]] = {}
    for (venue, inst), rows in sorted(groups.items()):
        key = f"{venue}:{inst}"
        if manifest.get("instruments", {}).get(key, {}).get("status") == "QUARANTINED":
            continue
        if len(rows) < min_bars:
            continue
        by_date: dict[str, tuple[float, float]] = {}
        for r in rows:
            dt_utc = datetime.fromisoformat(str(r["event_time"]).replace("Z", "+00:00")).astimezone(timezone.utc)
            by_date[dt_utc.date().isoformat()] = (float(r["close"]), float(r.get("volume", 1.0)))
        if len(by_date) >= min_bars:
            eligible[key] = by_date

    if len(eligible) < min_assets:
        raise ValueError(f"Need >= {min_assets} aligned eligible assets with >= {min_bars} bars; got {len(eligible)}")

    # Sort assets longest-history first; include assets while common history stays >= min_bars
    ranked = sorted(eligible.keys(), key=lambda k: (-len(eligible[k]), k))
    selected: list[str] = []
    common_dates: set[str] | None = None
    for sym in ranked:
        cand_dates = set(eligible[sym].keys()) if common_dates is None else (common_dates & set(eligible[sym].keys()))
        if len(cand_dates) >= min_bars:
            selected.append(sym)
            common_dates = cand_dates
            if len(selected) >= max_assets:
                break

    if len(selected) < min_assets or common_dates is None or len(common_dates) < min_bars:
        raise ValueError(f"Could not find >= {min_assets} assets sharing >= {min_bars} common UTC dates")

    common_ts = sorted(common_dates)
    prices = {
        sym: np.array([eligible[sym][ts][0] for ts in common_ts], dtype=np.float64)
        for sym in sorted(selected)
    }
    volumes = {
        sym: np.array([eligible[sym][ts][1] for ts in common_ts], dtype=np.float64)
        for sym in sorted(selected)
    }
    return prices, volumes, digest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--lookback", type=int, default=64)
    parser.add_argument("--d-model", type=int, default=128)
    parser.add_argument("--temporal-layers", type=int, default=3)
    parser.add_argument("--n-heads", type=int, default=4)
    parser.add_argument("--lr", type=float, default=3e-4)
    parser.add_argument("--weight-decay", type=float, default=1e-3)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--epochs", type=int, default=20)
    parser.add_argument("--folds", type=int, default=2)
    parser.add_argument("--embargo", type=int, default=5)
    parser.add_argument("--patience", type=int, default=5)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    parser.add_argument("--no-amp", action="store_true")
    parser.add_argument("--no-resume", action="store_true")
    args = parser.parse_args()

    import torch
    resolved_device = "cuda" if (args.device == "auto" and torch.cuda.is_available()) else (
        "cpu" if args.device == "auto" else args.device
    )

    prices, volumes, digest = _align_multi_asset_series(
        args.dataset,
        min_bars=max(args.lookback + 120, 180),
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    # Namespace checkpoints by dataset_sha256 prefix so mid-run Colab disconnects
    # resume seamlessly while new live Alpaca bars trigger clean retraining.
    ckpt_dir = args.output_dir / "checkpoints" / digest[:12]

    report = run_delta_qf_benchmark(
        prices,
        asset_volumes=volumes,
        lookback=args.lookback,
        horizons=(1, 5, 20),
        folds=args.folds,
        embargo=args.embargo,
        epochs=args.epochs,
        d_model=args.d_model,
        temporal_layers=args.temporal_layers,
        n_heads=args.n_heads,
        lr=args.lr,
        weight_decay=args.weight_decay,
        batch_size=args.batch_size,
        patience=args.patience,
        use_amp=not args.no_amp,
        seed=args.seed,
        device=resolved_device,
        checkpoint_dir=ckpt_dir,
        resume=not args.no_resume,
        dataset_sha256=digest,
    )
    report["dataset"] = str(args.dataset)
    report["dataset_sha256"] = digest
    report["device"] = resolved_device
    report["fp16_amp"] = bool((not args.no_amp) and resolved_device == "cuda")

    rep_path = args.output_dir / "delta_qf_t4_report.json"
    rep_path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({
        "status": report["status"],
        "device": resolved_device,
        "fp16_amp": report["fp16_amp"],
        "symbols": len(report["symbols"]),
        "folds": len(report["folds"]),
        "pbo": report["pbo"],
        "report": str(rep_path),
    }, indent=2), flush=True)


if __name__ == "__main__":
    main()
