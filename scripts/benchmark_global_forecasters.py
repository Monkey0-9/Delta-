"""Compare existing forecasters using supplied PIT market histories."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from finance_model.evaluation.global_forecasters import benchmark_market_file


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--lookback", type=int, default=20)
    parser.add_argument("--epochs", type=int, default=20)
    parser.add_argument("--extended", action="store_true",
                        help="Include TCN, NLinear, GRU-Attention, Huber, and validation-stacked ensemble")
    args = parser.parse_args()
    report = benchmark_market_file(
        args.dataset,
        lookback=args.lookback,
        epochs=args.epochs,
        include_extended=args.extended,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
    print(f"Research evaluation: {args.output}")


if __name__ == "__main__":
    main()
