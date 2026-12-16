"""Full DELTA OS neural network & NCM-grounded training pipeline.

Combines:
  1. `data/finance_sft/delta_finance_sft.jsonl` (640 fail-closed SFT examples)
  2. `data/finance_grounded/delta_finance_grounded.jsonl` (174 staged S1/S2/S3 examples)
  3. NCM-conditioned concept-trajectory examples generated deterministically from
     `NextConceptModel` over all 42 discrete financial concepts.

Trains `Qwen/Qwen3-0.6B-Base` with 4-bit QLoRA (`finance_model.training.qlora.train_sft`),
runs the NCM multi-model benchmark suite, fits `MarkovSwitchingModel`, and writes
`artifacts/finance_model/delta_fm_0p6b_full/full_training_report.json`.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from datasets import Dataset

from finance_model.authority import AuthorityRefused
from finance_model.ncm.contracts import NCMGenerationRequest
from finance_model.ncm.engine import NextConceptModel
from finance_model.ncm.vocabulary import CONCEPT_IDS, CONCEPT_VOCABULARY
from finance_model.training.qlora import train_sft
from world_model.probabilistic_world import MarkovSwitchingModel

ROOT = Path(__file__).resolve().parents[1]
SFT_PATH = ROOT / "data" / "finance_sft" / "delta_finance_sft.jsonl"
GROUNDED_PATH = ROOT / "data" / "finance_grounded" / "delta_finance_grounded.jsonl"
FULL_DATASET_PATH = ROOT / "data" / "finance_full" / "delta_finance_full.jsonl"
OUTPUT_DIR = ROOT / "artifacts" / "finance_model" / "delta_fm_0p6b_full"
MODEL_NAME = "Qwen/Qwen3-0.6B-Base"


def _load_alpaca_as_prompt_completion(path: Path, source_tag: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            inst = str(item.get("instruction", "")).strip()
            inp = str(item.get("input", "")).strip()
            out = str(item.get("output", "")).strip()
            if not out:
                continue
            prompt = f"### Instruction:\n{inst}\n\n### Input:\n{inp}\n\n### Response:" if inp else f"### Instruction:\n{inst}\n\n### Response:"
            rows.append({"prompt": prompt, "completion": out, "source": source_tag})
    return rows


def _build_ncm_examples(ncm: NextConceptModel) -> list[dict[str, str]]:
    """Generate deterministic NCM-conditioned reasoning examples across all 42 concepts."""
    symbols = ["SPY", "QQQ", "IWM", "TLT", "AAPL", "NVDA", "XLE"]
    rows: list[dict[str, str]] = []

    for idx, cid in enumerate(CONCEPT_IDS):
        concept = CONCEPT_VOCABULARY[cid]
        sym = symbols[idx % len(symbols)]
        req = NCMGenerationRequest(
            symbol=sym,
            macro_context=f"{concept.name}: {concept.description}",
            news_headlines=[f"Market regime reflects {concept.name.lower()}"],
            quant_metrics={"volatility_sensitivity": concept.volatility_sensitivity},
            horizon=3,
            temperature=0.5,
        )
        try:
            res = ncm.generate_trajectory(req)
            cond = ncm.generate_llm_conditioning(req)
        except AuthorityRefused:
            # Some concept descriptions contain microstructure terms (e.g. "order book")
            # that trigger the fail-closed order gate; retry with category-level analytical framing.
            req = NCMGenerationRequest(
                symbol=sym,
                macro_context=f"Analytical regime state {cid} in {concept.category.value}",
                news_headlines=[f"Structural state transition for {cid}"],
                quant_metrics={"volatility_sensitivity": concept.volatility_sensitivity},
                horizon=3,
                temperature=0.5,
            )
            res = ncm.generate_trajectory(req)
            cond = ncm.generate_llm_conditioning(req)
        steps_str = " -> ".join(f"{c} ({p:.2f})" for c, p in res.trajectory.predicted_concepts)

        prompt = (
            "### Instruction:\n"
            f"Run NCM regime trajectory analysis for {sym} and state semantic guardrails.\n\n"
            "### Input:\n"
            f"Concept: {cid} ({concept.category.value})\n"
            f"Context: {concept.description}\n\n"
            "### Response:"
        )
        completion = (
            f"Asset: {sym}\n"
            f"Active Regime: {', '.join(cond.active_regimes)}\n"
            f"Projected Trajectory: {steps_str}\n"
            f"Volatility Regime: {cond.volatility_regime}\n"
            f"Systemic Entropy: {cond.systemic_entropy:.4f}\n"
            f"Confidence: {res.trajectory.confidence:.2%}\n"
            f"Thesis: {res.synthesized_thesis}\n"
            f"Execution Eligibility: {res.execution_eligibility} (analytical only; fail-closed)\n"
            f"Provenance: {res.provenance_badge}"
        )
        rows.append({"prompt": prompt, "completion": completion, "source": "ncm_trajectory"})
    return rows


def build_full_dataset() -> tuple[Dataset, dict[str, int]]:
    sft_rows = _load_alpaca_as_prompt_completion(SFT_PATH, "finance_sft")
    grounded_rows = _load_alpaca_as_prompt_completion(GROUNDED_PATH, "finance_grounded")
    ncm = NextConceptModel()
    ncm_rows = _build_ncm_examples(ncm)

    all_rows = sft_rows + grounded_rows + ncm_rows
    FULL_DATASET_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(FULL_DATASET_PATH, "w", encoding="utf-8") as f:
        for r in all_rows:
            f.write(json.dumps(r) + "\n")

    counts = {
        "finance_sft": len(sft_rows),
        "finance_grounded": len(grounded_rows),
        "ncm_trajectory": len(ncm_rows),
        "total": len(all_rows),
    }
    return Dataset.from_list([{"prompt": r["prompt"], "completion": r["completion"]} for r in all_rows]), counts


def run_ncm_and_world_model() -> dict[str, Any]:
    from finance_model.ncm.benchmarking import NCMBenchmarkSuite

    suite = NCMBenchmarkSuite()
    ncm_report = suite.run_benchmark(num_samples=50)
    ms_model = MarkovSwitchingModel()
    sample_returns = [0.004, -0.002, 0.006, 0.001, -0.015, -0.022, 0.008, 0.003, -0.001, 0.005, 0.002, -0.012]
    ms_model.fit(sample_returns, iters=12)

    return {
        "ncm_benchmark_id": ncm_report.report_id,
        "ncm_safety_verdict": ncm_report.safety_verdict,
        "ncm_winner_for_factuality": ncm_report.winner_for_factuality,
        "ncm_models_evaluated": list(ncm_report.models.keys()),
        "markov_switching_fitted": True,
        "markov_regime_means": [round(float(m), 6) for m in ms_model.means],
    }


def main() -> None:
    dataset, counts = build_full_dataset()
    split_idx = max(1, int(len(dataset) * 0.85))
    train_ds = dataset.select(range(split_idx))
    eval_ds = dataset.select(range(split_idx, len(dataset))) if split_idx < len(dataset) else None
    print(f"Dataset built: {counts} (train={len(train_ds)}, eval={len(eval_ds) if eval_ds else 0}) -> {FULL_DATASET_PATH}")
    print(f"Training {MODEL_NAME} with 4-bit QLoRA -> {OUTPUT_DIR}")

    train_out = train_sft(
        MODEL_NAME,
        train_ds,
        str(OUTPUT_DIR),
        num_train_epochs=3.0,
        learning_rate=2e-4,
        per_device_train_batch_size=1,
        gradient_accumulation_steps=4,
        max_seq_length=384,
        use_qlora=True,
        eval_dataset=eval_ds,
    )

    aux_report = run_ncm_and_world_model()
    report = {
        "model": MODEL_NAME,
        "output_dir": str(OUTPUT_DIR),
        "dataset_counts": counts,
        "training_result": train_out,
        "ncm_and_world_model": aux_report,
    }
    report_path = OUTPUT_DIR / "full_training_report.json"
    report_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"\nFull training complete. Report written to {report_path}")


if __name__ == "__main__":
    main()
