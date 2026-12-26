"""Train the existing finance adapter on explicitly synthetic research examples.

This is not evidence of market forecasting performance. Prompt families are
kept in separate train/validation/test partitions; exchange coverage remains
UNAVAILABLE until provenance-checked market datasets are supplied.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = (ROOT / "data/finance_sft/delta_finance_sft.jsonl",
           ROOT / "data/finance_grounded/delta_finance_grounded.jsonl")
MODEL_NAME = "Qwen/Qwen3-0.6B-Base"
REQUESTED_VENUES = ("NYSE", "NASDAQ", "HKEX", "CME", "LSE", "TSE", "SSE", "SZSE")


def build_research_splits(paths=SOURCES, seed: int = 20261007):
    """Group by normalized instruction to prevent repeated templates leaking.

    The bundled data is synthetic and has no event timestamps, so this is a
    template holdout, not a chronological market backtest. Live market data
    must use a separate PIT-validated chronological evaluation pipeline.
    """
    groups, seen = {}, set()
    input_rows, duplicates = 0, 0
    source_manifest = []
    for path in paths:
        path = Path(path)
        content = path.read_bytes()
        source_manifest.append({"path": str(path), "sha256": hashlib.sha256(content).hexdigest()})
        for line in content.decode("utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            input_rows += 1
            instruction, context, answer = (row.get(k, "") for k in ("instruction", "input", "output"))
            if not all(isinstance(x, str) for x in (instruction, context, answer)) or not instruction.strip() or not answer.strip():
                raise ValueError(f"Invalid training example in {path}")
            instruction, context, answer = instruction.strip(), context.strip(), answer.strip()
            identity = (instruction, context, answer)
            if identity in seen:
                duplicates += 1
                continue
            seen.add(identity)
            # Group identical targets as well as repeated prompt families below.
            key = " ".join(instruction.casefold().split())
            prompt = f"### Instruction:\n{instruction}\n\n### Input:\n{context}\n\n### Response:"
            groups.setdefault(key, []).append({"prompt": prompt, "completion": answer,
                                               "source": str(path), "provenance": "SYNTHETIC_OR_UNVERIFIED"})
    # Merge prompt families connected by identical targets, transitively.
    parent = {key: key for key in groups}
    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key
    answers = {}
    for key, rows in groups.items():
        for row in rows:
            answer = " ".join(row["completion"].casefold().split())
            if answer in answers:
                parent[root(key)] = root(answers[answer])
            else:
                answers[answer] = key
    merged = {}
    for key, rows in groups.items():
        merged.setdefault(root(key), []).extend(rows)
    keys = sorted(merged, key=lambda k: hashlib.sha256(f"{seed}:{k}".encode()).hexdigest())
    if len(keys) < 6:
        raise ValueError("Need at least six independent prompt/answer groups for research holdouts")
    cut1, cut2 = int(len(keys) * .70), int(len(keys) * .85)
    partitions = {"train": keys[:cut1], "validation": keys[cut1:cut2], "test": keys[cut2:]}
    splits = {name: [row for key in selected for row in merged[key]] for name, selected in partitions.items()}
    manifest = {"input_rows": input_rows, "duplicates_removed": duplicates,
                "unique_rows": len(seen), "independent_groups": len(keys),
                "split_strategy": "prompt_and_exact_answer_group_holdout",
                "provenance_badge": "SYNTHETIC_OR_UNVERIFIED_RESEARCH_ONLY", "seed": seed,
                "sources": source_manifest,
                "split_rows": {k: len(v) for k, v in splits.items()},
                "split_groups": {k: len(v) for k, v in partitions.items()},
                "limitations": ["No verified exchange coverage or market timestamps",
                                "Template holdout does not establish trading or financial reasoning superiority",
                                "Generated NCM outputs are excluded as self-generated ground truth"]}
    return splits, manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=MODEL_NAME)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--epochs", type=float, default=1.0)
    parser.add_argument("--max-steps", type=int, default=-1)
    parser.add_argument("--max-length", type=int, default=512)
    parser.add_argument("--early-stopping-patience", type=int, default=3,
                        help="Stop after this many epochs without validation loss improvement")
    parser.add_argument("--seed", type=int, default=20261007)
    parser.add_argument("--revision", default=None, help="Pinned 40-character Hugging Face model commit SHA")
    parser.add_argument("--local-files-only", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    output = args.output or ROOT / "artifacts/finance_model" / datetime.now(timezone.utc).strftime("research_%Y%m%d_%H%M%S")
    # Preserve all previous adapters and split artifacts.
    output.mkdir(parents=True, exist_ok=False)
    splits, manifest = build_research_splits(seed=args.seed)
    for name, rows in splits.items():
        content = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        (output / f"{name}.jsonl").write_text(content, encoding="utf-8")
        manifest.setdefault("split_sha256", {})[name] = hashlib.sha256(content.encode()).hexdigest()
    (output / "dataset_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    report = {"model": args.model, "status": "PREPARED", "execution_eligible": False,
              "dataset": manifest, "exchange_evaluation": {
                  venue: {"status": "UNAVAILABLE", "reason": "No provenance-checked market evaluation dataset supplied"}
                  for venue in REQUESTED_VENUES},
              "world_model_training": {"status": "UNAVAILABLE", "reason": "No verified market-return series supplied"}}
    report_path = output / "full_training_report.json"
    def save():
        report_path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    save()
    print(json.dumps(manifest, indent=2), flush=True)
    if not args.prepare_only:
        try:
            report["status"] = "RUNNING"
            save()
            from datasets import Dataset

            from finance_model.training.qlora import train_sft
            report["training_result"] = train_sft(
                args.model, Dataset.from_list(splits["train"]), str(output / "adapter"),
                num_train_epochs=args.epochs, max_steps=args.max_steps,
                max_seq_length=args.max_length, gradient_accumulation_steps=4,
                eval_dataset=Dataset.from_list(splits["validation"]),
                test_dataset=Dataset.from_list(splits["test"]), seed=args.seed,
                local_files_only=args.local_files_only,
                early_stopping_patience=args.early_stopping_patience,
                revision=args.revision,
            )
            from finance_model.ncm.benchmarking import NCMBenchmarkSuite
            report["ncm_smoke_benchmark"] = NCMBenchmarkSuite().run_benchmark(20).model_dump()
            report["status"] = "COMPLETED_RESEARCH_ONLY"
        except Exception as exc:
            report["status"] = "FAILED"
            report["error"] = str(exc)
            save()
            raise
        save()
    print(f"Report: {report_path}", flush=True)


if __name__ == "__main__":
    main()
