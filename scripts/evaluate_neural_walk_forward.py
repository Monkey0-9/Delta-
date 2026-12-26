"""Evaluate all five neural forecasters across expanding chronological folds."""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from finance_model.evaluation.global_forecasters import load_market_histories
from finance_model.evaluation.neural_walk_forward import evaluate_series, harsh_evaluate_series


def evaluate_dataset(dataset: Path, output: Path, *, instruments=None, harsh: bool = False, **configuration) -> dict:
    if output.exists():
        raise ValueError("Output exists; choose a fresh report path")
    groups, digest = load_market_histories(dataset)
    manifest_path = dataset.with_suffix(".manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    if manifest and manifest.get("dataset_sha256") != digest:
        raise ValueError("Dataset manifest hash mismatch")
    available = {f"{venue}:{instrument}" for venue, instrument in groups}
    requested = set(instruments) if instruments is not None else available
    if not requested or requested - available:
        raise ValueError(f"Missing requested instruments: {sorted(requested - available)}")
    report = {"created_utc": datetime.now(timezone.utc).isoformat(),
              "status": "RUNNING", "dataset": str(dataset), "dataset_sha256": digest,
              "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest()
              if manifest_path.exists() else None,
              "evaluation_source_sha256": hashlib.sha256(
                  (Path(__file__).resolve().parents[1] / "finance_model/evaluation/neural_walk_forward.py").read_bytes()).hexdigest(),
              "execution_eligible": False, "instruments": {}, "excluded": {}}
    output.parent.mkdir(parents=True, exist_ok=True)
    def save():
        temporary = output.with_suffix(output.suffix + ".tmp")
        temporary.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
        temporary.replace(output)
    save()
    try:
        for (venue, instrument), rows in sorted(groups.items()):
            key = f"{venue}:{instrument}"
            if key not in requested:
                continue
            entry = manifest.get("instruments", {}).get(key, {})
            if entry.get("status") == "QUARANTINED":
                report["excluded"][key] = entry.get("reason", "QUARANTINED")
                continue
            print(f"Evaluating {key}: {len(rows)} observations", flush=True)
            eval_fn = harsh_evaluate_series if harsh else evaluate_series
            result = eval_fn([r["close"] for r in rows], **configuration)
            result["coverage"] = {"observations": len(rows), "first": rows[0]["event_time"],
                                  "last": rows[-1]["event_time"], "currency": rows[0]["currency"]}
            for fold in result["folds"]:
                bounds = fold["bounds"]
                fold["dates"] = {"train_end": rows[bounds["train_end"]-1]["event_time"],
                                 "validation_start": rows[bounds["validation_start"]]["event_time"],
                                 "validation_end": rows[bounds["validation_end"]-1]["event_time"],
                                 "test_start": rows[bounds["test_start"]]["event_time"],
                                 "test_end": rows[bounds["test_end"]-1]["event_time"]}
            report["instruments"][key] = result
            save()
        if not report["instruments"]:
            raise ValueError("No eligible research series evaluated")
        report["status"] = "COMPLETED_RESEARCH_ONLY"
    except Exception as exc:
        report["status"], report["error"] = "FAILED", str(exc)
        save()
        raise
    save()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--instrument", action="append")
    parser.add_argument("--folds", type=int, default=3)
    parser.add_argument("--lookback", type=int, default=20)
    parser.add_argument("--gap", type=int, default=1)
    parser.add_argument("--epochs", type=int, default=12)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--device", choices=("cpu", "cuda", "auto"), default="cpu")
    parser.add_argument("--harsh", action="store_true", help="Run purged harsh walk-forward with LR tuning, fine-tuning, neural ensemble, and StudentTHMM breakdown")
    args = parser.parse_args()
    report = evaluate_dataset(args.dataset, args.output, instruments=args.instrument,
                              harsh=args.harsh, folds=args.folds, lookback=args.lookback,
                              gap=args.gap, epochs=args.epochs, seed=args.seed, device=args.device)
    print(json.dumps({"status": report["status"], "output": str(args.output),
                      "instruments": len(report["instruments"])}, indent=2))


if __name__ == "__main__":
    main()
