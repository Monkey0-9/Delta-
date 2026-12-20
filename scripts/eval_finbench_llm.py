"""Evaluate base Qwen3-0.6B-Base and a trained LoRA adapter on FINBench v1 & v2."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import torch
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer

from finance_model.finbench import FINBench, finbench_dataset, finbench_v2_dataset


def _format_prompt(prompt: str) -> str:
    return f"### Instruction:\n{prompt}\n\n### Input:\n\n\n### Response:\n"


def _make_generator(model, tokenizer, device: torch.device, max_new_tokens: int = 96):
    def generate(prompt: str) -> str:
        text = _format_prompt(prompt)
        inputs = tokenizer(text, return_tensors="pt").to(device)
        with torch.no_grad():
            out = model.generate(
                **inputs,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                pad_token_id=tokenizer.eos_token_id,
                eos_token_id=tokenizer.eos_token_id,
            )
        gen_ids = out[0][inputs["input_ids"].shape[1]:]
        return tokenizer.decode(gen_ids, skip_special_tokens=True).strip()

    return generate


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-model", default="Qwen/Qwen3-0.6B-Base")
    parser.add_argument("--adapter", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--local-files-only", action="store_true")
    args = parser.parse_args()

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    dtype = torch.bfloat16 if torch.cuda.is_available() and torch.cuda.is_bf16_supported() else torch.float32

    tokenizer = AutoTokenizer.from_pretrained(args.base_model, local_files_only=args.local_files_only)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    base = AutoModelForCausalLM.from_pretrained(
        args.base_model,
        torch_dtype=dtype,
        local_files_only=args.local_files_only,
    ).to(device)
    base.eval()

    v1 = FINBench(finbench_dataset())
    v2 = FINBench(finbench_v2_dataset())

    base_fn = _make_generator(base, tokenizer, device)
    base_v1 = FINBench.aggregate(v1.run(base_fn))
    base_v2 = FINBench.aggregate(v2.run(base_fn))

    adapted = PeftModel.from_pretrained(base, str(args.adapter)).to(device)
    adapted.eval()
    adap_fn = _make_generator(adapted, tokenizer, device)
    adap_v1 = FINBench.aggregate(v1.run(adap_fn))
    adap_v2 = FINBench.aggregate(v2.run(adap_fn))

    report = {
        "base_model": args.base_model,
        "adapter": str(args.adapter),
        "device": str(device),
        "execution_eligible": False,
        "finbench_v1": {"base": base_v1, "adapter": adap_v1},
        "finbench_v2": {"base": base_v2, "adapter": adap_v2},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
