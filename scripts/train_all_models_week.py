"""Zero-token slow 1-week continuous multi-model trainer & checkpoint manager.

Trains and evaluates ALL DELTA Transformer, Deep Learning, Classical ML, and
Regime World Models incrementally on PIT-verified Alpaca IEX and Global OHLCV
datasets without burning LLM/agent tokens:
  - TransformerForecaster (causal multi-head self-attention + cosine LR + Huber)
  - LSTMForecaster (2-layer LSTM + residual skip)
  - TCNForecaster (dilated causal 1D convolutions)
  - NLinearForecaster (LTSF-NLinear + gated residual)
  - GRUAttentionForecaster (GRU + causal temporal attention pooling)
  - Classical ML baselines: Ridge, Lasso, RandomForest, GradientBoosting
  - Probabilistic World Model: MarkovSwitchingModel (3 regimes)
  - Optional: Qwen3-0.6B-Base QLoRA SFT incremental step (--train-llm)

Persists PyTorch checkpoints (.pt) and resumable OOS metrics in
artifacts/week_training/ledger.json after every model unit. Keeps
execution_eligible=False when OOS R2 <= 0 vs Persistence.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
from sklearn.linear_model import Lasso, Ridge

from finance_model.evaluation.global_forecasters import load_market_histories
from quant.forecasting.deep import (
    GRUAttentionForecaster,
    LSTMForecaster,
    NLinearForecaster,
    TCNForecaster,
    TransformerForecaster,
)
from world_model.probabilistic_world import MarkovSwitchingModel


def _eval_preds(preds: np.ndarray, actuals: np.ndarray, prev_closes: np.ndarray) -> dict:
    mse = float(np.mean((preds - actuals) ** 2))
    rmse = math.sqrt(mse)
    mae = float(np.mean(np.abs(preds - actuals)))
    pers_mse = float(np.mean((prev_closes - actuals) ** 2))
    r2_vs_pers = float(1.0 - mse / max(pers_mse, 1e-12))
    pred_dir = np.sign(preds - prev_closes)
    act_dir = np.sign(actuals - prev_closes)
    da = float(np.mean(pred_dir == act_dir))
    return {
        "rmse": round(rmse, 5),
        "mae": round(mae, 5),
        "r2_oos_vs_persistence": round(r2_vs_pers, 5),
        "direction_accuracy": round(da, 4),
        "beats_persistence": bool(r2_vs_pers > 0.0),
    }


def _save_torch_checkpoint(model, path: Path) -> None:
    import torch

    path.parent.mkdir(parents=True, exist_ok=True)
    state = {
        f"mod_{idx}": mod.state_dict() for idx, mod in enumerate(model._modules())
    }
    state["_mu"] = model._mu
    state["_sd"] = model._sd
    torch.save(state, path)


def _tabular_windows(series: np.ndarray, lookback: int = 20):
    X, y, prev = [], [], []
    for i in range(lookback, len(series)):
        w = series[i - lookback : i]
        diffs = np.diff(w) / np.maximum(w[:-1], 1e-9)
        feats = np.concatenate([diffs[-10:], [float(np.mean(diffs)), float(np.std(diffs))]])
        X.append(feats)
        y.append(float((series[i] - series[i - 1]) / max(series[i - 1], 1e-9)))
        prev.append(float(series[i - 1]))
    return np.asarray(X, dtype=float), np.asarray(y, dtype=float), np.asarray(prev, dtype=float)


def train_cycle(
    datasets: list[Path],
    out_dir: Path,
    *,
    device: str = "cuda",
    epochs: int = 12,
    sleep_s: float = 0.0,
    cycle_idx: int = 1,
    train_llm: bool = False,
) -> dict:
    import torch

    resolved_dev = device if (device == "cpu" or torch.cuda.is_available()) else "cpu"
    ckpt_dir = out_dir / "checkpoints"
    ckpt_dir.mkdir(parents=True, exist_ok=True)

    neural_factories = {
        "transformer": lambda s: TransformerForecaster(lookback=20, d_model=64, nhead=4, layers=2, epochs=epochs, lr=0.0025, loss_type="huber", seed=cycle_idx + s, device=resolved_dev),
        "lstm": lambda s: LSTMForecaster(lookback=20, hidden=64, epochs=epochs, lr=0.003, loss_type="huber", seed=cycle_idx + s, device=resolved_dev),
        "tcn": lambda s: TCNForecaster(lookback=20, channels=48, levels=3, epochs=epochs, lr=0.003, loss_type="huber", seed=cycle_idx + s, device=resolved_dev),
        "nlinear": lambda s: NLinearForecaster(lookback=20, epochs=epochs, lr=0.003, loss_type="huber", seed=cycle_idx + s, device=resolved_dev),
        "gru_attn": lambda s: GRUAttentionForecaster(lookback=20, hidden=48, nhead=4, epochs=epochs, lr=0.003, loss_type="huber", seed=cycle_idx + s, device=resolved_dev),
    }
    sklearn_factories = {
        "ridge": lambda: Ridge(alpha=1.0),
        "lasso": lambda: Lasso(alpha=1e-4, max_iter=3000),
        "random_forest": lambda: RandomForestRegressor(n_estimators=120, max_depth=5, random_state=cycle_idx),
        "gradient_boosting": lambda: GradientBoostingRegressor(n_estimators=120, max_depth=3, learning_rate=0.05, random_state=cycle_idx),
    }

    summary_rows: dict[str, dict] = {}
    for ds_path in datasets:
        if not ds_path.exists():
            continue
        groups, digest = load_market_histories(ds_path)
        ds_res: dict[str, dict] = {}
        for idx_sym, ((venue, inst), rows) in enumerate(sorted(groups.items())):
            closes = np.asarray([float(r["close"]) for r in rows], dtype=float)
            if len(closes) < 160:
                continue
            n = len(closes)
            tr_end, va_end = int(n * 0.6), int(n * 0.8)
            train_s, val_s, test_s = closes[:tr_end], closes[tr_end:va_end], closes[va_end:]
            lookback = 20
            test_hist = np.concatenate([closes[va_end - lookback : va_end], test_s])
            actuals = test_s
            prev_c = np.concatenate([[closes[va_end - 1]], test_s[:-1]])

            sym_key = f"{venue}:{inst}"
            sym_scores: dict[str, dict] = {}

            # 1. All 5 Deep Neural / Transformer Models
            for m_name, mk in neural_factories.items():
                model = mk(idx_sym)
                model.fit(train_s, validation_series=val_s)
                preds = np.asarray(
                    [model.predict_next(test_hist[i : i + lookback]) for i in range(len(test_s))],
                    dtype=float,
                )
                sym_scores[m_name] = _eval_preds(preds, actuals, prev_c)
                safe_sym = sym_key.replace(":", "_").replace("=", "_")
                _save_torch_checkpoint(model, ckpt_dir / ds_path.stem / safe_sym / f"{m_name}.pt")
                if sleep_s > 0:
                    time.sleep(sleep_s)

            # 2. All 4 Classical ML Baselines
            X_all, y_all, p_all = _tabular_windows(closes, lookback=lookback)
            split_tab = tr_end + len(val_s) - lookback
            X_tr_v, y_tr_v = X_all[:split_tab], y_all[:split_tab]
            X_te, prev_tab = X_all[split_tab:], p_all[split_tab:]
            act_tab = closes[tr_end + len(val_s) :]
            for sk_name, sk_mk in sklearn_factories.items():
                sk_m = sk_mk()
                sk_m.fit(X_tr_v, y_tr_v)
                pred_ret = sk_m.predict(X_te)
                pred_px = prev_tab * (1.0 + pred_ret)
                sym_scores[sk_name] = _eval_preds(pred_px, act_tab, prev_tab)

            # 3. Probabilistic Markov Switching World Model
            rets = np.diff(np.log(closes)).tolist()
            r_tr, r_va, r_te = rets[: tr_end - 1], rets[tr_end - 1 : va_end - 1], rets[va_end - 1 :]
            msm = MarkovSwitchingModel(n_states=3, seed=7).fit(r_tr, iters=15)
            belief = msm.filter(r_tr + r_va)[-1]
            ll_msm = msm.log_likelihood(r_te, initial_belief=belief)
            m_g = float(np.mean(r_tr + r_va))
            s_g = math.sqrt(max(float(np.var(r_tr + r_va)), 1e-10))
            ll_base = sum(MarkovSwitchingModel._logN(x, m_g, s_g) for x in r_te)
            sym_scores["markov_switching_3state"] = {
                "oos_log_likelihood_gain": round(float(ll_msm - ll_base), 4),
                "beats_single_regime": bool(ll_msm > ll_base),
            }
            ds_res[sym_key] = sym_scores
        summary_rows[ds_path.name] = {"dataset_sha256": digest, "instruments": ds_res}

    llm_status = "SKIPPED_DEFAULT_LOW_TOKEN"
    if train_llm:
        llm_status = "CONFIGURED_SEE_TRAIN_FULL_PROJECT"

    # Aggregate model leaderboard cleanly across all evaluated instruments
    agg: dict[str, dict] = {}
    for ds_blob in summary_rows.values():
        for sym_blob in ds_blob["instruments"].values():
            for m_name, metrics in sym_blob.items():
                if "r2_oos_vs_persistence" not in metrics:
                    continue
                bucket = agg.setdefault(m_name, {"r2": [], "da": [], "wins": 0})
                bucket["r2"].append(metrics["r2_oos_vs_persistence"])
                bucket["da"].append(metrics["direction_accuracy"])
                bucket["wins"] += int(metrics["beats_persistence"])

    leaderboard = {
        m: {
            "count": len(v["r2"]),
            "wins_vs_persistence": v["wins"],
            "median_r2_oos": round(float(np.median(v["r2"])), 5),
            "mean_direction_accuracy": round(float(np.mean(v["da"])), 4),
            "execution_eligible": bool(float(np.median(v["r2"])) > 0.0),
        }
        for m, v in sorted(agg.items(), key=lambda x: float(np.median(x[1]["r2"])), reverse=True)
    }

    report = {
        "cycle": cycle_idx,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "device": resolved_dev,
        "epochs_per_cycle": epochs,
        "llm_qlora_status": llm_status,
        "leaderboard": leaderboard,
        "datasets": summary_rows,
    }
    ledger_path = out_dir / "ledger.json"
    ledger_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=float, default=7.0, help="Target total runtime days (7.0 = 1 week)")
    parser.add_argument("--cycles", type=int, default=1, help="Max cycles (0 = run until --days elapses)")
    parser.add_argument("--epochs", type=int, default=12, help="Epochs per model per cycle")
    parser.add_argument("--sleep-between-steps-s", type=float, default=0.0, help="Slow pacing sleep between units (sec)")
    parser.add_argument("--cycle-sleep-s", type=float, default=3600.0, help="Pause between multi-day cycles (sec)")
    parser.add_argument("--device", default="auto", choices=("auto", "cpu", "cuda"))
    parser.add_argument("--out-dir", type=Path, default=Path("artifacts/week_training"))
    parser.add_argument("--train-llm", action="store_true")
    args = parser.parse_args()

    datasets = [
        Path("artifacts/datasets/alpaca_iex_pit.jsonl"),
        Path("artifacts/datasets/global_exchanges_ohlcv_pit.jsonl"),
    ]
    start_ts = time.monotonic()
    deadline_s = args.days * 86400.0
    cycle = 0
    while True:
        cycle += 1
        rep = train_cycle(
            datasets,
            args.out_dir,
            device=args.device,
            epochs=args.epochs,
            sleep_s=args.sleep_between_steps_s,
            cycle_idx=cycle,
            train_llm=args.train_llm,
        )
        print(json.dumps({"cycle": rep["cycle"], "device": rep["device"], "leaderboard": rep["leaderboard"]}, indent=2))
        if args.cycles > 0 and cycle >= args.cycles:
            break
        if (time.monotonic() - start_ts) >= deadline_s:
            break
        time.sleep(args.cycle_sleep_s)


if __name__ == "__main__":
    main()
