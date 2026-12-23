"""Build a quarantine-aware summary without overwriting raw training evidence."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np


def summarize(run: Path, dataset: Path, process_exit_code: int) -> dict:
    ledger_path = run / "ledger.json"
    ledger = json.loads(ledger_path.read_text())
    manifest_path = dataset.with_suffix(".manifest.json")
    manifest = json.loads(manifest_path.read_text())
    digest = hashlib.sha256(dataset.read_bytes()).hexdigest()
    data = ledger["datasets"][dataset.name]
    if digest != data["dataset_sha256"]:
        raise ValueError("Dataset hash mismatch")
    quarantined = {key: value.get("reason", "QUARANTINED")
                   for key, value in manifest.get("instruments", {}).items()
                   if value.get("status") == "QUARANTINED"}
    included = {key: value for key, value in data["instruments"].items() if key not in quarantined}
    models = {}
    for scores in included.values():
        for name, metrics in scores.items():
            if "r2_oos_vs_persistence" in metrics:
                models.setdefault(name, []).append(metrics["r2_oos_vs_persistence"])
    report = {
        "process_exit_code": process_exit_code,
        "process_status": "CLEAN_EXIT" if process_exit_code == 0 else "NONZERO_EXIT_REQUIRES_INVESTIGATION",
        "ledger_sha256": hashlib.sha256(ledger_path.read_bytes()).hexdigest(),
        "dataset_sha256": digest, "trained_instruments": len(data["instruments"]),
        "included_instruments": len(included), "quarantined": quarantined,
        "forecast_metrics": {name: {"median_r2_oos": float(np.median(values)),
                                     "wins_vs_persistence": sum(v > 0 for v in values),
                                     "instrument_count": len(values)}
                             for name, values in models.items()},
        "neural_checkpoint_count": len(list((run / "checkpoints").rglob("*.pt"))),
        "execution_eligible": False,
        "limitations": ["Retrospective adjusted/revised data, not verified PIT vintages",
                        "Research universe is not survivorship unbiased",
                        "Three neural epochs are a bounded experiment, not convergence evidence",
                        "Forecast metrics do not include trading costs or establish profit",
                        "Yahoo continuous futures roll conventions and LSE quote units require further normalization"],
    }
    (run / "research_summary.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--process-exit-code", type=int, required=True)
    args = parser.parse_args()
    print(json.dumps(summarize(args.run, args.dataset, args.process_exit_code), indent=2))
