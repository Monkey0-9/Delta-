"""Run the joint statistical/neural market research harness on supplied data."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from finance_model.evaluation.global_forecasters import load_market_histories
from finance_model.evaluation.market_model_harness import evaluate_market_models


def run(dataset: Path, output: Path, **config):
    if output.exists():
        raise FileExistsError(output)
    groups, digest = load_market_histories(dataset)
    manifest_path = dataset.with_suffix(".manifest.json")
    if not manifest_path.is_file():
        raise ValueError("Dataset manifest required")
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    if manifest.get("dataset_sha256") != digest:
        raise ValueError("Dataset manifest hash mismatch")
    root = Path(__file__).resolve().parents[1]
    sources = ("finance_model/evaluation/market_model_harness.py",
               "finance_model/evaluation/neural_walk_forward.py",
               "quant/regime/hmm_enhanced.py", "quant/regime/jump_model.py",
               "quant/forecasting/deep.py", "learning/adaptation/online_ensemble.py",
               "scripts/evaluate_market_models.py")
    report = {"dataset_sha256": digest,
              "source_hashes": {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                                for name in sources}, "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
              "configuration": config, "execution_eligible": False,
              "promotion_eligible": False, "instruments": {}, "excluded": {}}
    for (venue, instrument), rows in sorted(groups.items()):
        key = f"{venue}:{instrument}"
        entry = manifest.get("instruments", {}).get(key)
        if not entry or entry.get("status") == "QUARANTINED":
            report["excluded"][key] = "Missing manifest entry or quarantined"
            continue
        result = evaluate_market_models([r["close"] for r in rows], **config)
        result["coverage"] = {"first": rows[0]["event_time"], "last": rows[-1]["event_time"],
                              "observations": len(rows), "currency": rows[0]["currency"]}
        report["instruments"][key] = result
    if not report["instruments"]:
        raise ValueError("No eligible research instruments")
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(report, indent=2, allow_nan=False)
    with output.open("x", encoding="utf-8") as handle:
        handle.write(payload)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--folds", type=int, default=3)
    parser.add_argument("--epochs", type=int, default=12)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--device", choices=("cpu", "cuda", "auto"), default="cpu")
    parser.add_argument("--include-neural", action="store_true")
    args = vars(parser.parse_args())
    dataset, output = args.pop("dataset"), args.pop("output")
    run(dataset, output, **args)


if __name__ == "__main__":
    main()
