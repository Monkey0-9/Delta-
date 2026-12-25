from __future__ import annotations

import argparse
from pathlib import Path
from finance_model.model_source import model_revision

from datasets import load_dataset
from peft import LoraConfig


def validate_preference_dataset(dataset) -> None:
    if not len(dataset):
        raise ValueError("Preference dataset is empty")
    for row in dataset:
        if not all(isinstance(row.get(k), str) and row[k].strip()
                   for k in ("prompt", "chosen", "rejected")):
            raise ValueError("Preference rows require non-empty prompt, chosen and rejected strings")
        if row["chosen"].strip() == row["rejected"].strip():
            raise ValueError("Chosen and rejected responses must differ")


def train(
    model_name: str,
    dataset_path: str,
    output_dir: str,
    *,
    revision: str | None = None,
    local_files_only: bool = False,
) -> None:
    pinned_revision = model_revision(model_name, revision, local_files_only=local_files_only)
    local_dataset = Path(dataset_path).resolve(strict=True)
    dataset = load_dataset(  # nosec B615 -- built-in JSON reader over an existing local path
        "json",
        data_files=str(local_dataset),
        split="train",
    )
    validate_preference_dataset(dataset)
    # Resolve once so DPO's internally constructed tokenizer cannot resolve a
    # different mutable branch than the base model.
    local_model = Path(model_name)
    if not local_model.is_dir():
        from huggingface_hub import snapshot_download
        local_model = Path(snapshot_download(  # nosec B615 -- model_revision validated immutable commit or offline mode
            repo_id=model_name, revision=pinned_revision, local_files_only=local_files_only))
    from trl import DPOConfig, DPOTrainer
    from finance_model.training.runtime import TrainingRuntime
    runtime = TrainingRuntime.detect()

    peft_config = LoraConfig(
        r=64,
        lora_alpha=128,
        lora_dropout=0.05,
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=[
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
        ],
    )

    args = DPOConfig(
        output_dir=output_dir,
        num_train_epochs=1,
        per_device_train_batch_size=1,
        gradient_accumulation_steps=16,
        learning_rate=5e-6,
        bf16=runtime.bf16,
        fp16=runtime.fp16,
        max_length=8192,
        logging_steps=10,
        report_to="none",
        seed=42,
        model_init_kwargs={"local_files_only": True,
                           "trust_remote_code": False},
    )

    trainer = DPOTrainer(
        model=str(local_model.resolve()),
        args=args,
        train_dataset=dataset,
        peft_config=peft_config,
    )

    trainer.train()
    trainer.save_model(output_dir)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument("--model", required=True)
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--revision", help="Immutable model Hub commit")
    parser.add_argument("--local-files-only", action="store_true")

    args = parser.parse_args()

    train(
        args.model,
        args.dataset,
        args.output,
        revision=args.revision,
        local_files_only=args.local_files_only,
    )
