"""Generate notebooks/delta_colab_week_trainer.ipynb for Google Colab GPU training."""
from __future__ import annotations

import json
from pathlib import Path


def build_notebook() -> dict:
    cells = [
        {
            "cell_type": "markdown",
            "metadata": {},
            "source": [
                "# DELTA OS — Full Multi-Model 1-Week Continuous GPU Trainer (Colab + Alpaca Paper)\n",
                "\n",
                "Trains all DELTA Transformer, LSTM, TCN, NLinear, GRU-Attention, Classical ML (Ridge, Lasso, RandomForest, GradientBoosting), Markov-Switching Regime, and Qwen3-0.6B-Base QLoRA models slowly over multi-day checkpoints with **zero LLM token overhead**.\n",
                "\n",
                "**Governance:** Never store real-money broker keys or enable live trading. Use Paper Alpaca only or historical PIT datasets.",
            ],
        },
        {
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": [
                "# 1. Clone repo & install dependencies\n",
                "!git clone https://github.com/Monkey0-9/Delta-.git || (cd Delta- && git pull)\n",
                "%cd Delta-\n",
                "!pip install -q torch scikit-learn pandas numpy scipy httpx yfinance peft transformers trl datasets accelerate\n",
                "import torch\n",
                "print('CUDA:', torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU')\n",
            ],
        },
        {
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": [
                "# 2. Optional: configure Alpaca Paper credentials in Google Colab Secrets (userdata) or getpass\n",
                "import os\n",
                "try:\n",
                "    from google.colab import userdata\n",
                "    os.environ['APCA_API_KEY_ID'] = userdata.get('APCA_API_KEY_ID') or ''\n",
                "    os.environ['APCA_API_SECRET_KEY'] = userdata.get('APCA_API_SECRET_KEY') or ''\n",
                "except Exception:\n",
                "    pass\n",
                "!PYTHONPATH=. python scripts/build_global_market_dataset.py --expanded --output artifacts/datasets/global_exchanges_ohlcv_pit.jsonl\n",
            ],
        },
        {
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": [
                "# 3. Launch checkpointed 1-week slow multi-model CUDA training (--days 7 --cycles 0)\n",
                "# Adjust --cycles 1 for a fast verification cycle or --cycles 0 --sleep-between-steps-s 30 for slow multi-day training.\n",
                "!PYTHONPATH=. python scripts/train_all_models_week.py --device auto --epochs 24 --cycles 1\n",
            ],
        },
        {
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": [
                "# 4. Optional: Qwen3-0.6B-Base QLoRA SFT on GPU (artifacts/finance_model)\n",
                "!PYTHONPATH=. python scripts/train_full_project.py --epochs 3\n",
            ],
        },
    ]
    return {
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.11"},
            "accelerator": "GPU",
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def main() -> None:
    out = Path("notebooks/delta_colab_week_trainer.ipynb")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(build_notebook(), indent=2), encoding="utf-8")
    print(f"Generated {out} ({out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
