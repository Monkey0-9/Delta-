"""Run bounded daily-horizon research against an explicit local dataset."""
import argparse
import json
from pathlib import Path
from uuid import uuid4

from delta_os.safety import atomic_write_json
from research.style_training import train_dataset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--symbol", required=True)
    parser.add_argument("--styles", nargs="+", default=["swing", "positional", "investment"])
    parser.add_argument("--costs-bps", type=float, default=10)
    parser.add_argument("--out-dir", type=Path, default=Path("artifacts/style_training"))
    args = parser.parse_args()
    run = args.out_dir / f"run-{uuid4().hex}"
    run.mkdir(parents=True, exist_ok=False)
    summary = []
    for style in args.styles:
        try:
            report = train_dataset(args.dataset, args.symbol, style, args.costs_bps)
        except (ValueError, OSError) as exc:
            summary.append({"style": style, "status": "UNAVAILABLE", "reason": str(exc)})
            continue
        atomic_write_json(run / f"{report['style']}.json", report)
        summary.append({"style": report["style"], "status": report["status"],
                        "direction_accuracy": report["test"]["direction_accuracy"],
                        "test_samples": report["test"]["samples"],
                        "beats_baseline_mse": report["beats_baseline_mse"],
                        "execution_eligible": False})
    atomic_write_json(run / "summary.json", {"results": summary})
    print(json.dumps({"output": str(run), "results": summary}, indent=2))
    if any(r["status"] == "UNAVAILABLE" for r in summary):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
