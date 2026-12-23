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
                "# DELTA OS - Colab Research Training and Monitor\n\n",
                "Runs DELTA's supported numerical forecasting and regime research workflows and saves results to Google Drive. Default: one bounded research cycle; repeated fitting on an unchanged holdout is not evidence of improvement. Colab does not guarantee uninterrupted runtime. This does not train every software component or authorize live trading.\n\n",
                "Requests Yahoo history from 1926 and separately downloads the Kenneth French US market research series. Actual coverage is reported per source; Yahoo cannot provide a century for every asset. French returns are compounded into a labeled research index, not executable quotes. Both are revised retrospective data with modeled timestamps. Use the updated local repository; unpushed changes are not present in a fresh GitHub clone. The optional finance language model requires a separate text corpus."
            ],
        },
        {
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": [
                "# One-cell setup, bounded training cycles, and live status monitor. Re-run after a Colab reconnect.\n",
                "from google.colab import drive\n",
                "drive.mount('/content/drive')\n",
                "from pathlib import Path\n",
                "import datetime, hashlib, json, os, subprocess, sys, time\n",
                "REPO = Path('/content/Delta-')\n",
                "OUT = Path('/content/drive/MyDrive/delta_century_training')\n",
                "MAX_CYCLES = 1  # Increase only under a separately defined evaluation protocol.\n",
                "OUT.mkdir(parents=True, exist_ok=True)\n",
                "if not REPO.exists():\n",
                "    subprocess.run(['git', 'clone', 'https://github.com/Monkey0-9/Delta-.git', str(REPO)], check=True)\n",
                "else:\n",
                "    subprocess.run(['git', '-C', str(REPO), 'pull', '--ff-only'], check=True)\n",
                "assert (REPO / 'scripts/build_french_market_history.py').exists(), 'Upload the updated Delta repository; the remote clone lacks the century-data workflow.'\n",
                "sys.path.insert(0, str(REPO))\n",
                "try:\n",
                "    import torch, sklearn, yfinance, datasets, peft\n",
                "except ImportError:\n",
                "    subprocess.run([sys.executable, '-m', 'pip', 'install', '-q', '-e', '.[ml]', 'yfinance'], cwd=REPO, check=True)\n",
                "import torch\n",
                "print({'cuda': torch.cuda.is_available(), 'device': torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU'})\n",
                "assert torch.cuda.is_available(), 'Select GPU in Runtime > Change runtime type before training.'\n",
                "DATA = REPO / 'artifacts/datasets/yahoo_century_request.jsonl'\n",
                "DRIVE_DATA = OUT / 'yahoo_century_request.jsonl'\n",
                "if not DATA.exists() and DRIVE_DATA.exists():\n",
                "    DATA.parent.mkdir(parents=True, exist_ok=True); DATA.write_bytes(DRIVE_DATA.read_bytes())\n",
                "if not DATA.exists():\n",
                "    subprocess.run([sys.executable, '-m', 'scripts.build_global_market_dataset', '--expanded', '--start', '1926-12-21', '--end', '2026-12-21', '--output', str(DATA)], cwd=REPO, check=True)\n",
                "FRENCH = OUT / 'french_market_history.jsonl'\n",
                "if not FRENCH.exists():\n",
                "    subprocess.run([sys.executable, '-m', 'scripts.build_french_market_history', '--output', str(FRENCH)], cwd=REPO, check=True)\n",
                "from finance_model.evaluation.global_forecasters import load_market_histories\n",
                "histories, data_hash = load_market_histories(DATA)\n",
                "data_info = {'sha256': data_hash, 'instruments': len(histories), 'rows': sum(len(v) for v in histories.values()), 'source': 'yfinance; research only; source licensing not independently verified'}\n",
                "(OUT / 'dataset_manifest.json').write_text(json.dumps(data_info, indent=2))\n",
                "if not DRIVE_DATA.exists() or hashlib.sha256(DRIVE_DATA.read_bytes()).hexdigest() != data_hash:\n",
                "    DRIVE_DATA.write_bytes(DATA.read_bytes())\n",
                "print('DATA', json.dumps(data_info))\n",
                "state_file = OUT / 'week_state.json'\n",
                "state = json.loads(state_file.read_text()) if state_file.exists() else {'started_utc': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'cycles_completed': 0, 'target_hours': 168}\n",
                "state.setdefault('next_cycle', state['cycles_completed'] + 1)\n",
                "started = datetime.datetime.fromisoformat(state['started_utc'])\n",
                "stop_at = started + datetime.timedelta(hours=state['target_hours'])\n",
                "while state['cycles_completed'] < MAX_CYCLES and datetime.datetime.now(datetime.timezone.utc) < stop_at:\n",
                "    cycle = state['next_cycle']\n",
                "    cycle_dir = OUT / 'cycles' / f'cycle_{cycle:05d}_{datetime.datetime.now(datetime.timezone.utc).strftime(\"%Y%m%dT%H%M%SZ\")}'\n",
                "    cycle_dir.mkdir(parents=True, exist_ok=True)\n",
                "    state['next_cycle'] = cycle + 1\n",
                "    state['active_cycle'] = cycle\n",
                "    state_file.write_text(json.dumps(state, indent=2))\n",
                "    log_path = cycle_dir / 'cycle.log'\n",
                "    print(f'[{datetime.datetime.now(datetime.timezone.utc).isoformat()}] starting cycle {cycle}; log={log_path}', flush=True)\n",
                "    with log_path.open('a', encoding='utf-8') as log:\n",
                "        proc = subprocess.Popen([sys.executable, '-u', '-m', 'scripts.train_all_models_week', '--dataset', str(DATA), '--dataset', str(FRENCH), '--device', 'auto', '--epochs', '30', '--days', '0.00001', '--cycles', '1', '--cycle-sleep-s', '0', '--out-dir', str(cycle_dir)], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)\n",
                "        for line in proc.stdout:\n",
                "            print(line, end='', flush=True); log.write(line); log.flush()\n",
                "        code = proc.wait()\n",
                "    world_path = cycle_dir / 'world_model_global_eval.json'\n",
                "    if code == 0:\n",
                "        with log_path.open('a', encoding='utf-8') as log:\n",
                "            world = subprocess.run([sys.executable, '-m', 'scripts.train_world_model_global', '--dataset', str(DATA), '--output', str(world_path)], cwd=REPO, stdout=log, stderr=subprocess.STDOUT)\n",
                "        code = world.returncode\n",
                "    state['last_cycle_utc'] = datetime.datetime.now(datetime.timezone.utc).isoformat()\n",
                "    state['last_exit_code'] = code\n",
                "    state['cycles_completed'] += int(code == 0)\n",
                "    state['active_cycle'] = None\n",
                "    state['dataset_sha256'] = data_hash\n",
                "    state_file.write_text(json.dumps(state, indent=2))\n",
                "    latest = OUT / 'latest_status.json'\n",
                "    latest.write_text(json.dumps({'cycle': cycle, 'exit_code': code, 'cycle_dir': str(cycle_dir), 'dataset_sha256': data_hash, 'updated_utc': state['last_cycle_utc']}, indent=2))\n",
                "    elapsed_h = (datetime.datetime.now(datetime.timezone.utc) - started).total_seconds() / 3600\n",
                "    print('MONITOR', {'cycle': cycle, 'exit': code, 'completed': state['cycles_completed'], 'elapsed_h': round(elapsed_h, 2)}, flush=True)\n",
                "    if code != 0: raise RuntimeError(f'Training cycle {cycle} failed; see {log_path}')\n",
                "    if state['cycles_completed'] < MAX_CYCLES: time.sleep(300)\n",
                "print('168-hour target reached. State:', state)\n",
            ],
        },
        {
            "cell_type": "markdown",
            "metadata": {},
            "source": [
                "## Optional language model fine-tuning\n\n",
                "Run this as a separate job when wanted. It uses the bundled synthetic or unverified finance corpus and a unique Drive output directory. LLM token loss does not demonstrate trading performance.\n"
            ],
        },
        {
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": [
                "# Optional: run once; this may take substantial GPU time and downloads model weights.\n",
                "llm_out = OUT / ('finance_llm_adapter_' + datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ'))\n",
                "subprocess.run([sys.executable, '-m', 'scripts.train_full_project', '--epochs', '1', '--output', str(llm_out)], cwd=REPO, check=True)\n",
            ],
        },
        {
            "cell_type": "markdown",
            "metadata": {},
            "source": [
                "NCM is deterministic software in this repository; Rust, the TUI, risk controls, and execution code require software verification rather than model training. Artifacts remain research-only. Never enable live trading based on this notebook."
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
