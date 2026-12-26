from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from finance_model.model_source import model_revision

import torch
from datasets import Dataset
from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
from transformers import (
    AutoModelForCausalLM,
    AutoTokenizer,
    DataCollatorForSeq2Seq,
    EarlyStoppingCallback,
    Trainer,
    TrainingArguments,
    set_seed,
)


@dataclass(frozen=True)
class TrainingConfig:
    model_name: str
    output_dir: str
    num_train_epochs: float = 1.0
    learning_rate: float = 2e-4
    per_device_train_batch_size: int = 1
    gradient_accumulation_steps: int = 1
    max_seq_length: int = 256
    use_qlora: bool = True
    allow_remote_code: bool = False  # Stage-2 L5: explicit opt-in, default False
    enable_gradient_checkpointing: bool = True  # Stage-2 L4
    seed: int = 20261007
    max_steps: int = -1
    local_files_only: bool = False
    early_stopping_patience: int = 3
    revision: str | None = None


def validate_training_splits(dataset, eval_dataset=None, test_dataset=None) -> None:
    """Reject empty splits and shared inputs before loading model weights.

    This catches exact inputs after whitespace normalization, including the
    same prompt paired with different answers. It cannot detect semantic or
    temporal contamination; callers still need domain-specific split rules.
    """
    seen = {}
    for name, rows in (("train", dataset), ("validation", eval_dataset), ("test", test_dataset)):
        if rows is None:
            continue
        if not len(rows):
            raise ValueError(f"{name} dataset is empty")
        for row in rows:
            _example_to_text(row)
            if "text" in row and ("prompt" in row or "completion" in row):
                raise ValueError("Ambiguous example: use text or prompt/completion, not both")
            value = row["text"] if "text" in row else row["prompt"]
            identity = " ".join(value.split())
            previous = seen.setdefault(identity, name)
            if previous != name:
                raise ValueError(f"Input overlap between {previous} and {name} datasets")


def cuda_available() -> bool:
    return bool(torch.cuda.is_available())


def bitsandbytes_available() -> bool:
    try:
        import bitsandbytes  # noqa: F401
        return True
    except Exception:
        return False


def qlora_available() -> bool:
    return cuda_available() and bitsandbytes_available()


def build_quantization_config() -> Any | None:
    """
    Use 4-bit QLoRA only when CUDA + bitsandbytes are available.

    CPU environments intentionally fall back to ordinary LoRA.
    """
    if not qlora_available():
        return None

    from transformers import BitsAndBytesConfig

    if torch.cuda.is_bf16_supported():
        compute_dtype = torch.bfloat16
    else:
        compute_dtype = torch.float16

    return BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=compute_dtype,
        bnb_4bit_use_double_quant=True,
    )


def build_lora_config() -> LoraConfig:
    return LoraConfig(
        r=16,
        lora_alpha=32,
        lora_dropout=0.05,
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=[
            "q_proj",
            "k_proj",
            "v_proj",
            "o_proj",
            "gate_proj",
            "up_proj",
            "down_proj",
        ],
    )


def _example_to_text(example: dict[str, Any]) -> str:
    if "text" in example:
        text = example["text"]
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be a non-empty string")
        return text

    prompt = example.get("prompt")
    completion = example.get("completion")
    if not all(isinstance(value, str) and value.strip() for value in (prompt, completion)):
        raise ValueError("prompt and completion must be non-empty strings")

    return f"{prompt}\n{completion}".strip()


def _tokenize_dataset(
    dataset: Dataset,
    tokenizer: AutoTokenizer,
    max_seq_length: int,
) -> Dataset:
    if max_seq_length < 2:
        raise ValueError("max_seq_length must be >= 2")

    def tokenize(example: dict[str, Any]) -> dict[str, Any]:
        full_text = _example_to_text(example)
        if "text" in example:
            ids = tokenizer(full_text, add_special_tokens=False)["input_ids"]
            labels = ids.copy()
        else:
            # Tokenize the segments separately so boundary merges cannot shift
            # the response mask. The newline belongs to the prompt.
            prompt_ids = tokenizer(example["prompt"] + "\n", add_special_tokens=False)["input_ids"]
            response_ids = tokenizer(example["completion"], add_special_tokens=False)["input_ids"]
            ids = prompt_ids + response_ids
            labels = [-100] * len(prompt_ids) + response_ids
        if tokenizer.eos_token_id is not None and (not ids or ids[-1] != tokenizer.eos_token_id):
            ids.append(tokenizer.eos_token_id)
            labels.append(tokenizer.eos_token_id)
        ids, labels = ids[:max_seq_length], labels[:max_seq_length]
        # Causal LM shifts labels by one; an unmasked first token is insufficient.
        if not any(label != -100 for label in labels[1:]):
            raise ValueError("No supervised response tokens remain; increase max_seq_length")
        return {"input_ids": ids, "attention_mask": [1] * len(ids), "labels": labels}

    return dataset.map(
        tokenize,
        remove_columns=dataset.column_names,
        desc="Tokenizing DELTA FM dataset",
    )


def _load_model(
    config: TrainingConfig,
) -> tuple[Any, bool]:

    revision = model_revision(config.model_name, config.revision, local_files_only=config.local_files_only)
    quantization_config = build_quantization_config() if config.use_qlora else None

    kwargs: dict[str, Any] = {
        "trust_remote_code": bool(config.allow_remote_code),
        "local_files_only": config.local_files_only,
    }

    if quantization_config is not None:
        kwargs.update(
            {
                "quantization_config": quantization_config,
                "device_map": "auto",
                "torch_dtype": (
                    torch.bfloat16
                    if torch.cuda.is_bf16_supported()
                    else torch.float16
                ),
            }
        )

        actual_qlora = True

    else:
        # CPU smoke path.
        kwargs["torch_dtype"] = torch.float32
        actual_qlora = False

    model = AutoModelForCausalLM.from_pretrained(  # nosec B615 -- validated immutable revision or local/offline source
        config.model_name,
        revision=revision,
        **kwargs,
    )

    return model, actual_qlora


def train_sft(
    model_name: str,
    dataset: Dataset,
    output_dir: str,
    num_train_epochs: float = 1.0,
    learning_rate: float = 2e-4,
    per_device_train_batch_size: int = 1,
    gradient_accumulation_steps: int = 1,
    max_seq_length: int = 256,
    use_qlora: bool = True,
    eval_dataset: Dataset | None = None,
    *,
    test_dataset: Dataset | None = None,
    seed: int = 20261007,
    max_steps: int = -1,
    local_files_only: bool = False,
    early_stopping_patience: int = 3,
    revision: str | None = None,
) -> dict[str, Any]:

    if len(dataset) == 0:
        raise ValueError(
            "DELTA FM training dataset is empty. "
            "Provide at least one training example."
        )

    config = TrainingConfig(
        model_name=model_name,
        output_dir=output_dir,
        num_train_epochs=num_train_epochs,
        learning_rate=learning_rate,
        per_device_train_batch_size=per_device_train_batch_size,
        gradient_accumulation_steps=gradient_accumulation_steps,
        max_seq_length=max_seq_length,
        use_qlora=use_qlora,
        seed=seed,
        max_steps=max_steps,
        local_files_only=local_files_only,
        early_stopping_patience=early_stopping_patience,
        revision=revision,
    )
    import math
    for name, value, minimum in (("per_device_train_batch_size", per_device_train_batch_size, 1),
                                  ("gradient_accumulation_steps", gradient_accumulation_steps, 1),
                                  ("max_seq_length", max_seq_length, 2), ("seed", seed, 0),
                                  ("early_stopping_patience", early_stopping_patience, 1)):
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    if isinstance(max_steps, bool) or not isinstance(max_steps, int):
        raise ValueError("max_steps must be an integer")
    if (not math.isfinite(learning_rate) or learning_rate <= 0
            or not math.isfinite(num_train_epochs) or num_train_epochs <= 0
            or per_device_train_batch_size < 1 or gradient_accumulation_steps < 1
            or max_seq_length < 2 or (max_steps != -1 and max_steps < 1)):
        raise ValueError("Invalid training configuration")
    validate_training_splits(dataset, eval_dataset, test_dataset)
    pinned_revision = model_revision(model_name, revision, local_files_only=local_files_only)
    # Set the seed before initializing adapters, not just inside Trainer.
    set_seed(config.seed)
    if any(Path(output_dir).glob("adapter_*")):
        raise ValueError("Output already contains an adapter; use a fresh output directory")

    Path(output_dir).mkdir(
        parents=True,
        exist_ok=True,
    )

    tokenizer = AutoTokenizer.from_pretrained(  # nosec B615 -- source validated before output creation
        config.model_name,
        revision=pinned_revision,
        trust_remote_code=bool(config.allow_remote_code),
        local_files_only=config.local_files_only,
    )

    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    tokenizer.padding_side = "right"

    tokenized_dataset = _tokenize_dataset(
        dataset,
        tokenizer,
        config.max_seq_length,
    )
    tokenized_eval = (
        _tokenize_dataset(eval_dataset, tokenizer, config.max_seq_length)
        if eval_dataset is not None and len(eval_dataset) > 0
        else None
    )
    tokenized_test = (
        _tokenize_dataset(test_dataset, tokenizer, config.max_seq_length)
        if test_dataset is not None and len(test_dataset) > 0 else None
    )

    model, actual_qlora = _load_model(config)
    if actual_qlora:
        model = prepare_model_for_kbit_training(
            model, use_gradient_checkpointing=config.enable_gradient_checkpointing,
            gradient_checkpointing_kwargs={"use_reentrant": False},
        )
    model.config.use_cache = False

    lora_config = build_lora_config()

    model = get_peft_model(
        model,
        lora_config,
    )

    if config.enable_gradient_checkpointing:
        model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})

    model.print_trainable_parameters()

    # Stage-2 L3 precision agrees with hardware capability (tested).
    _use_bf16 = bool(cuda_available() and torch.cuda.is_bf16_supported())
    _use_fp16 = bool(cuda_available() and not _use_bf16)
    _steps_per_epoch = max(1, len(tokenized_dataset) // max(1, config.per_device_train_batch_size * config.gradient_accumulation_steps))
    _total_est_steps = max(1, int(_steps_per_epoch * config.num_train_epochs))
    _warmup_steps = max(1, int(0.06 * _total_est_steps)) if _total_est_steps >= 10 else 0
    training_args = TrainingArguments(
        output_dir=config.output_dir,
        num_train_epochs=config.num_train_epochs,
        learning_rate=config.learning_rate,
        lr_scheduler_type="cosine",
        warmup_steps=_warmup_steps,
        weight_decay=0.01,
        optim="paged_adamw_8bit" if actual_qlora else "adamw_torch",
        per_device_train_batch_size=config.per_device_train_batch_size,
        per_device_eval_batch_size=1,
        gradient_accumulation_steps=config.gradient_accumulation_steps,
        logging_steps=1,
        eval_strategy="epoch" if tokenized_eval is not None else "no",
        save_strategy="epoch" if tokenized_eval is not None else "no",
        save_total_limit=2,
        load_best_model_at_end=tokenized_eval is not None,
        metric_for_best_model="eval_loss" if tokenized_eval is not None else None,
        greater_is_better=False if tokenized_eval is not None else None,
        report_to=[],
        remove_unused_columns=False,
        fp16=_use_fp16,
        bf16=_use_bf16,
        tf32=_use_bf16,
        dataloader_pin_memory=False,
        seed=config.seed,
        data_seed=config.seed,
        max_steps=config.max_steps,
        max_grad_norm=1.0,
    )
    # Plain Trainer preserves our pretokenized response masks. A language-model
    # collator may rebuild labels and silently train on prompts or padding.
    trainer = Trainer(
        model=model,
        args=training_args,
        train_dataset=tokenized_dataset,
        eval_dataset=tokenized_eval,
        processing_class=tokenizer,
        data_collator=DataCollatorForSeq2Seq(tokenizer, label_pad_token_id=-100),
        callbacks=[EarlyStoppingCallback(early_stopping_patience=config.early_stopping_patience)]
        if tokenized_eval is not None else [],
    )
    baseline_metrics = trainer.evaluate() if tokenized_eval is not None else {}
    if "eval_loss" in baseline_metrics and not math.isfinite(baseline_metrics["eval_loss"]):
        raise ValueError("Non-finite baseline loss; refusing training")
    result = trainer.train()
    eval_metrics = trainer.evaluate() if tokenized_eval is not None else {}
    test_metrics = (trainer.evaluate(tokenized_test, metric_key_prefix="test")
                    if tokenized_test is not None else {})
    measured_losses = [result.training_loss, baseline_metrics.get("eval_loss"),
                       eval_metrics.get("eval_loss"), test_metrics.get("test_loss")]
    if any(value is not None and not math.isfinite(value) for value in measured_losses):
        raise ValueError("Non-finite loss; refusing to save training artifact")

    trainer.save_model(config.output_dir)
    tokenizer.save_pretrained(config.output_dir)

    # Stage-2 L6 per-run manifest: dataset/model/tokenizer/config/seed/hw/precision.
    write_run_manifest(config, dataset, actual_qlora, _use_fp16, _use_bf16,
                       model_revision=getattr(model.config, "_commit_hash", None),
                       tokenizer_revision=tokenizer.init_kwargs.get("_commit_hash"),
                       eval_dataset=eval_dataset, test_dataset=test_dataset)
    payload = _train_return_payload(config, dataset, result, actual_qlora, eval_metrics)
    payload.update({"baseline_eval_loss": baseline_metrics.get("eval_loss"),
                    "test_loss": test_metrics.get("test_loss"),
                    "optimizer_steps": int(trainer.state.global_step),
                    "epochs_completed": float(trainer.state.epoch or 0),
                    "selection_metric": "validation_loss" if tokenized_eval is not None else None,
                    "best_validation_loss": trainer.state.best_metric,
                    "best_checkpoint": trainer.state.best_model_checkpoint,
                    "execution_eligible": False})
    return payload

def write_run_manifest(config: TrainingConfig, dataset: Dataset,
                       actual_qlora: bool, use_fp16: bool, use_bf16: bool, *,
                       model_revision: str | None = None, tokenizer_revision: str | None = None,
                       eval_dataset: Dataset | None = None, test_dataset: Dataset | None = None) -> Path:
    """Stage-2 L6: per-run dataset_hash/model_rev/tokenizer_rev/git/sha manifest."""
    import hashlib
    import json
    import subprocess
    from importlib.metadata import version, PackageNotFoundError
    try:
        git_commit = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parents[2],
            stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        git_commit = "unknown"
    def fingerprint(rows):
        if rows is None:
            return None
        digest = hashlib.sha256()
        for row in rows:
            digest.update(json.dumps(row, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8"))
            digest.update(b"\n")
        return digest.hexdigest()
    dataset_hash = fingerprint(dataset)
    packages = {}
    for package in ("torch", "transformers", "peft", "datasets", "accelerate", "bitsandbytes"):
        try:
            packages[package] = version(package)
        except PackageNotFoundError:
            packages[package] = "UNAVAILABLE"
    cfg_hash = hashlib.sha256(repr(config).encode()).hexdigest()[:16]
    manifest = {
        "model_name": config.model_name,
        "dataset_hash": dataset_hash,
        "dataset_rows": len(dataset),
        "model_revision": model_revision or "UNAVAILABLE",
        "tokenizer_rev": tokenizer_revision or "UNAVAILABLE",
        "configuration": asdict(config),
        "package_versions": packages,
        "training_source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "validation_dataset_hash": fingerprint(eval_dataset),
        "test_dataset_hash": fingerprint(test_dataset),
        "config_hash": cfg_hash,
        "seed": config.seed,
        "git_commit": git_commit,
        "hardware": "cuda" if cuda_available() else "cpu",
        "precision": "bf16" if use_bf16 else ("fp16" if use_fp16 else "fp32"),
        "qlora": actual_qlora,
        "gradient_checkpointing": config.enable_gradient_checkpointing,
        "allow_remote_code": config.allow_remote_code,
        "response_only_loss": "text" not in dataset.column_names,
        "max_steps": config.max_steps,
        "execution_eligible": False,
    }
    out = Path(config.output_dir) / "run_manifest.json"
    out.write_text(json.dumps(manifest, indent=2))
    return out


def _train_return_payload(config: TrainingConfig, dataset: Dataset, result: object,
                          actual_qlora: bool, eval_metrics: dict[str, Any] | None = None) -> dict:
    payload = {
        "output_dir": config.output_dir,
        "model_name": config.model_name,
        "device": "cuda" if cuda_available() else "cpu",
        "qlora": actual_qlora,
        "lora": True,
        "train_examples": len(dataset),
        "train_loss": getattr(
            result,
            "training_loss",
            None,
        ),
    }
    if eval_metrics and "eval_loss" in eval_metrics:
        payload["eval_loss"] = float(eval_metrics["eval_loss"])
    return payload
