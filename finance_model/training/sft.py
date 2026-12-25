from __future__ import annotations

import argparse
from pathlib import Path

from datasets import load_dataset


def prepare_sft_dataset(dataset):
    """Training-correctness gate (P0): every row must format to non-empty
    text via the `text` column or a prompt+completion pair (the contract
    qlora._example_to_text enforces at tokenize time). Anything else fails
    closed here instead of mis-training downstream. Returns row count."""
    cols = set(getattr(dataset, "column_names", []) or [])
    if "text" in cols:
        blanks = sum(1 for row in dataset if not isinstance(row.get("text"), str) or not row["text"].strip())
        if blanks:
            raise ValueError(
                f"SFT dataset has {blanks} blank `text` rows — refusing.")
        if len(dataset) == 0:
            raise ValueError("SFT dataset is empty — refusing.")
        return len(dataset)
    if "prompt" in cols and "completion" in cols:
        bad = sum(1 for row in dataset
                  if not all(isinstance(row.get(key), str) and row[key].strip()
                             for key in ("prompt", "completion")))
        if bad:
            raise ValueError(
                f"SFT dataset has {bad} rows with blank prompt/completion.")
        if len(dataset) == 0:
            raise ValueError("SFT dataset is empty — refusing.")
        return len(dataset)
    raise ValueError(
        f"SFT dataset schema {sorted(cols)} has no `text` column and no "
        f"prompt+completion pair — refusing (would mis-train).")


def train(
    model_name: str,
    dataset_path: str,
    output_dir: str,
    *,
    max_seq_length: int = 2048,
    epochs: float = 1.0,
    learning_rate: float = 2e-4,
    seed: int = 20260925,
    revision: str | None = None,
    local_files_only: bool = False,
) -> None:

    local_dataset = Path(dataset_path).resolve(strict=True)
    dataset = load_dataset(  # nosec B615 -- built-in JSON reader over an existing local path
        "json",
        data_files=str(local_dataset),
        split="train",
    )
    prepare_sft_dataset(dataset)
    from finance_model.training.qlora import train_sft

    train_sft(
        model_name, dataset, output_dir,
        max_seq_length=max_seq_length,
        num_train_epochs=epochs,
        learning_rate=learning_rate,
        gradient_accumulation_steps=16,
        seed=seed,
        revision=revision,
        local_files_only=local_files_only,
    )


def main() -> None:

    parser = argparse.ArgumentParser(
        description="DELTA Finance Model SFT/QLoRA training"
    )

    parser.add_argument(
        "--model",
        required=True,
    )

    parser.add_argument(
        "--dataset",
        required=True,
    )

    parser.add_argument(
        "--output",
        required=True,
    )

    parser.add_argument(
        "--max-length",
        type=int,
        default=2048,
    )

    parser.add_argument(
        "--epochs",
        type=float,
        default=1.0,
    )

    parser.add_argument(
        "--learning-rate",
        type=float,
        default=2e-4,
    )

    parser.add_argument(
        "--seed",
        type=int,
        default=20260925,
    )

    parser.add_argument("--revision", help="Immutable model Hub commit")
    parser.add_argument("--local-files-only", action="store_true")
    args = parser.parse_args()

    train(
        model_name=args.model,
        dataset_path=args.dataset,
        output_dir=args.output,
        max_seq_length=args.max_length,
        epochs=args.epochs,
        learning_rate=args.learning_rate,
        seed=args.seed,
        revision=args.revision,
        local_files_only=args.local_files_only,
    )


if __name__ == "__main__":
    main()
