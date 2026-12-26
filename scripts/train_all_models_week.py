"""Run bounded multi-model research cycles and save per-cycle artifacts.

Trains and evaluates DELTA Transformer, Deep Learning, Classical ML, and
Regime World Models on provenance-tagged Alpaca IEX and Global OHLCV
research datasets. Timestamp ordering alone does not establish PIT validity:
  - TransformerForecaster (causal multi-head self-attention + cosine LR + Huber)
  - LSTMForecaster (2-layer LSTM + residual skip)
  - TCNForecaster (dilated causal 1D convolutions)
  - NLinearForecaster (LTSF-NLinear + gated residual)
  - GRUAttentionForecaster (GRU + causal temporal attention pooling)
  - Classical ML baselines: Ridge, Lasso, RandomForest, GradientBoosting
  - Probabilistic World Model: MarkovSwitchingModel (3 regimes)
  - LLM training is separate; --train-llm reports that it did not run here.

Persists PyTorch checkpoints (.pt) and cycle OOS metrics in
artifacts/week_training/ledger.json. A later cycle retrains; checkpoints are
evidence artifacts, not resume state. All results remain research-only.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from dataclasses import asdict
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
from world_model.probabilistic_world import (
    MarkovSwitchingModel,
    MertonJumpDiffusion,
    StatisticalJumpModel,
    StudentTHMM,
)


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
    state["training_metadata"] = {
        "class": type(model).__name__, "lookback": model._lookback,
        "seed": model._seed, "epochs_requested": model._epochs,
        "epochs_run": len(model.history_), "best_epoch": model.best_epoch_,
        "learning_rate": model._lr, "loss": model._loss_type,
        "validation_history": model.history_, "torch_version": str(torch.__version__),
    }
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


def restore_neural_checkpoint(model, path: Path):
    """Restore weights into an explicitly configured matching architecture, for inference.

    This does not resume optimizer state or authorize model promotion.
    """
    import torch

    state = torch.load(path, map_location="cpu", weights_only=True)
    metadata = state.get("training_metadata", {})
    if metadata.get("class") != type(model).__name__ or metadata.get("lookback") != model._lookback:
        raise ValueError("Checkpoint class/lookback does not match the configured model")
    mu, sd = float(state["_mu"]), float(state["_sd"])
    if not math.isfinite(mu) or not math.isfinite(sd) or sd <= 0:
        raise ValueError("Invalid checkpoint scaler")
    modules = model._modules()
    if {key for key in state if key.startswith("mod_")} != {f"mod_{i}" for i in range(len(modules))}:
        raise ValueError("Checkpoint module count does not match")
    model._fitted = False
    for index, module in enumerate(modules):
        module.load_state_dict(state[f"mod_{index}"], strict=True)
    model._mu, model._sd = mu, sd
    model._to_device(torch.device("cpu"))
    model._mode(False)
    model._fitted = True
    return model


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

    resolved_dev = "cuda" if device != "cpu" and torch.cuda.is_available() else "cpu"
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
    evaluated_instruments = 0
    for ds_path in datasets:
        if not ds_path.exists():
            continue
        groups, digest = load_market_histories(ds_path)
        manifest_path = ds_path.with_suffix(".manifest.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
        if manifest and manifest.get("dataset_sha256") != digest:
            raise ValueError(f"Dataset manifest hash mismatch: {ds_path}")
        ds_res: dict[str, dict] = {}
        summary_rows[ds_path.name] = {"dataset_sha256": digest, "instruments": ds_res, "coverage": {}}
        for idx_sym, ((venue, inst), rows) in enumerate(sorted(groups.items())):
            if manifest.get("instruments", {}).get(f"{venue}:{inst}", {}).get("status") == "QUARANTINED":
                print(f"Skipping quarantined {venue}:{inst}", flush=True)
                continue
            closes = np.asarray([float(r["close"]) for r in rows], dtype=float)
            if len(closes) < 160:
                continue
            n = len(closes)
            tr_end, va_end = int(n * 0.6), int(n * 0.8)
            train_s, val_s, test_s = closes[:tr_end], closes[tr_end:va_end], closes[va_end:]
            lookback = 20
            actuals = test_s
            prev_c = np.concatenate([[closes[va_end - 1]], test_s[:-1]])

            sym_key = f"{venue}:{inst}"
            evaluated_instruments += 1
            sym_scores: dict[str, dict] = {}
            print(f"Training {sym_key}: {n} observations ({rows[0]['event_time']} to {rows[-1]['event_time']})", flush=True)

            # 1. All 5 Deep Neural / Transformer Models
            neural_val_mse: dict[str, float] = {}
            neural_test_preds: dict[str, np.ndarray] = {}
            for m_name, mk in neural_factories.items():
                model = mk(idx_sym)
                model.fit(train_s, validation_series=val_s)
                val_preds = model.predict_history(closes[:va_end], start=tr_end)
                neural_val_mse[m_name] = float(np.mean((val_preds - val_s) ** 2))
                preds = model.predict_history(closes, start=va_end)
                neural_test_preds[m_name] = preds
                sym_scores[m_name] = _eval_preds(preds, actuals, prev_c)
                safe_sym = sym_key.replace(":", "_").replace("=", "_")
                _save_torch_checkpoint(model, ckpt_dir / ds_path.stem / safe_sym / f"{m_name}.pt")
                print(f"Completed {sym_key} {m_name}", flush=True)
                if sleep_s > 0:
                    time.sleep(sleep_s)

            # 2. All 4 Classical ML Baselines
            X_all, y_all, p_all = _tabular_windows(closes, lookback=lookback)
            split_tab = tr_end - lookback
            test_tab_start = va_end - lookback
            X_train = X_all[:split_tab]
            X_val = X_all[split_tab:test_tab_start]
            y_train = y_all[:split_tab]
            y_val = y_all[split_tab:test_tab_start]
            X_te, prev_tab = X_all[test_tab_start:], p_all[test_tab_start:]
            act_tab = closes[tr_end + len(val_s) :]
            sk_test_preds: dict[str, np.ndarray] = {}
            sk_val_mse_px: dict[str, float] = {}
            for sk_name, sk_mk in sklearn_factories.items():
                sk_m = sk_mk()
                sk_m.fit(X_train, y_train)
                if len(X_val):
                    val_pred = sk_m.predict(X_val)
                    val_mse = float(np.mean((val_pred - y_val) ** 2))
                    prev_val = p_all[split_tab:test_tab_start]
                    val_px = prev_val * (1.0 + val_pred)
                    sk_val_mse_px[sk_name] = float(np.mean((val_px - val_s) ** 2))
                else:
                    val_mse = float("inf")
                    sk_val_mse_px[sk_name] = float("inf")
                # Refit on train + validation only after recording validation score.
                selected_model = sk_mk()
                selected_model.fit(np.concatenate([X_train, X_val]), np.concatenate([y_train, y_val]))
                import joblib
                model_dir = ckpt_dir / ds_path.stem / sym_key.replace(":", "_").replace("=", "_")
                model_dir.mkdir(parents=True, exist_ok=True)
                joblib.dump(selected_model, model_dir / f"{sk_name}.joblib")
                pred_ret = selected_model.predict(X_te)
                pred_px = prev_tab * (1.0 + pred_ret)
                sk_test_preds[sk_name] = pred_px
                sym_scores[sk_name] = {
                    **_eval_preds(pred_px, act_tab, prev_tab),
                    "validation_mse_return": round(val_mse, 10),
                }

            # 2b. Validation-weighted Lasso + Neural Ensemble (zero test leakage)
            candidates = {
                "lasso": (sk_val_mse_px.get("lasso", float("inf")), sk_test_preds["lasso"]),
                **{
                    k: (neural_val_mse[k], neural_test_preds[k])
                    for k in ("lstm", "gru_attn", "tcn", "transformer")
                    if k in neural_test_preds
                },
            }
            valid_cands = {k: v for k, v in candidates.items() if math.isfinite(v[0]) and v[0] > 0}
            if valid_cands:
                inv_mses = {k: 1.0 / v[0] for k, v in valid_cands.items()}
                # 50% Lasso + 50% inverse-val-MSE neural blend for balanced linear/nonlinear variance reduction
                neural_keys = [k for k in valid_cands if k != "lasso"]
                weights = {}
                if "lasso" in valid_cands and neural_keys:
                    weights["lasso"] = 0.5
                    n_sum = sum(inv_mses[k] for k in neural_keys)
                    for k in neural_keys:
                        weights[k] = 0.5 * inv_mses[k] / n_sum
                else:
                    tot = sum(inv_mses.values())
                    weights = {k: inv_mses[k] / tot for k in valid_cands}
                ens_preds = sum(weights[k] * valid_cands[k][1] for k in weights)
                ens_eval = _eval_preds(ens_preds, actuals, prev_c)
                mag = np.abs(ens_preds - prev_c) / np.maximum(prev_c, 1e-9)
                q80 = float(np.quantile(mag, 0.80))
                hc_mask = mag >= q80
                hc_da = float(np.mean(np.sign(ens_preds[hc_mask] - prev_c[hc_mask]) == np.sign(actuals[hc_mask] - prev_c[hc_mask]))) if hc_mask.any() else 0.0
                sym_scores["lasso_neural_ensemble"] = {
                    **ens_eval,
                    "high_conviction_top20pct_da": round(hc_da, 4),
                    "weights": {k: round(v, 4) for k, v in weights.items()},
                }

            # 3. Probabilistic Regime & Jump World Models (Gaussian HMM, Student-t HMM, Statistical Jump Model, Merton Jump-Diffusion)
            rets = np.diff(np.log(closes)).tolist()
            r_tr, r_va, r_te = rets[: tr_end - 1], rets[tr_end - 1 : va_end - 1], rets[va_end - 1 :]
            msm = MarkovSwitchingModel(n_states=3, seed=7).fit(r_tr, iters=15)
            (model_dir / "markov_switching_3state.json").write_text(
                json.dumps(asdict(msm), indent=2), encoding="utf-8")
            belief = msm.filter(r_tr + r_va)[-1]
            ll_msm = msm.log_likelihood(r_te, initial_belief=belief)
            m_g = float(np.mean(r_tr))
            s_g = math.sqrt(max(float(np.var(r_tr)), 1e-10))
            ll_base = sum(MarkovSwitchingModel._logN(x, m_g, s_g) for x in r_te)

            t_hmm = StudentTHMM(n_states=3, df=5.0, seed=7).fit(r_tr, iters=20)
            (model_dir / "student_t_hmm_3state.json").write_text(
                json.dumps(asdict(t_hmm), indent=2), encoding="utf-8")
            t_belief = t_hmm.filter(r_tr + r_va)[-1]
            ll_thmm = t_hmm.log_likelihood(r_te, initial_belief=t_belief)

            sjm = StatisticalJumpModel(n_states=3, jump_penalty=25.0).fit(r_tr, iters=15)
            (model_dir / "statistical_jump_3state.json").write_text(
                json.dumps(asdict(sjm), indent=2), encoding="utf-8")
            sjm_te = sjm.predict_online(r_te)
            sjm_jumps = sum(1 for i in range(1, len(sjm_te)) if sjm_te[i] != sjm_te[i - 1])

            mjd = MertonJumpDiffusion().fit(r_tr, iters=20)
            (model_dir / "merton_jump_diffusion.json").write_text(
                json.dumps(asdict(mjd), indent=2), encoding="utf-8")
            ll_mjd = mjd.log_likelihood(r_te)

            best_regime_ll = max(ll_msm, ll_thmm, ll_mjd)
            sym_scores["markov_switching_3state"] = {
                "oos_log_likelihood_gain": round(float(ll_msm - ll_base), 4),
                "student_t_hmm_oos_ll_gain": round(float(ll_thmm - ll_base), 4),
                "merton_jump_oos_ll_gain": round(float(ll_mjd - ll_base), 4),
                "merton_jump_intensity": round(float(mjd.jump_intensity), 4),
                "sjm_test_jumps": sjm_jumps,
                "beats_single_regime": bool(best_regime_ll > ll_base),
            }
            ds_res[sym_key] = sym_scores
            summary_rows[ds_path.name]["coverage"][sym_key] = {
                "observations": n, "first_event": rows[0]["event_time"],
                "last_event": rows[-1]["event_time"],
                "train_end": rows[tr_end - 1]["event_time"],
                "validation_end": rows[va_end - 1]["event_time"],
                "point_in_time_verified": all(r.get("point_in_time_verified") is True for r in rows),
            }
            progress = out_dir / "progress.json"
            temporary = progress.with_suffix(".tmp")
            temporary.write_text(json.dumps({"status": "RUNNING", "cycle": cycle_idx,
                "updated_utc": datetime.now(timezone.utc).isoformat(),
                "completed_instruments": evaluated_instruments, "datasets": summary_rows}, indent=2), encoding="utf-8")
            temporary.replace(progress)

    if evaluated_instruments == 0:
        configured = [str(path) for path in datasets]
        raise ValueError(
            "No configured dataset contains an instrument with at least 160 bars; "
            f"checked: {configured}"
        )

    llm_status = "SKIPPED_DEFAULT"
    if train_llm:
        # Do not report an LLM training step that this process did not run.
        # The separate trainer has its own dataset, dependency, and artifact gates.
        llm_status = "NOT_RUN_USE_SCRIPTS_TRAIN_FULL_PROJECT"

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
            # A single holdout forecast score cannot authorize execution.
            "execution_eligible": False,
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
    temporary = ledger_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, indent=2), encoding="utf-8")
    temporary.replace(ledger_path)
    progress = out_dir / "progress.json"
    temporary = progress.with_suffix(".tmp")
    temporary.write_text(json.dumps({"status": "COMPLETED", "cycle": cycle_idx,
        "completed_instruments": evaluated_instruments, "ledger": str(ledger_path)}, indent=2), encoding="utf-8")
    temporary.replace(progress)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=float, default=7.0, help="Target total runtime days (7.0 = 1 week)")
    parser.add_argument("--cycles", type=int, default=0, help="Max cycles (0 = run until --days elapses)")
    parser.add_argument("--epochs", type=int, default=12, help="Epochs per model per cycle")
    parser.add_argument("--sleep-between-steps-s", type=float, default=0.0, help="Slow pacing sleep between units (sec)")
    parser.add_argument("--cycle-sleep-s", type=float, default=3600.0, help="Pause between multi-day cycles (sec)")
    parser.add_argument("--device", default="auto", choices=("auto", "cpu", "cuda"))
    parser.add_argument("--out-dir", type=Path, default=Path("artifacts/week_training"))
    parser.add_argument("--train-llm", action="store_true")
    parser.add_argument("--dataset", type=Path, action="append", help="Explicit input dataset; repeat for multiple files")
    args = parser.parse_args()

    if not math.isfinite(args.days) or args.days <= 0:
        parser.error("--days must be a positive finite number")
    if args.cycles < 0:
        parser.error("--cycles must be non-negative (0 runs until --days elapses)")
    if args.epochs < 1:
        parser.error("--epochs must be at least 1")
    if not math.isfinite(args.cycle_sleep_s) or args.cycle_sleep_s < 0:
        parser.error("--cycle-sleep-s must be finite and non-negative")

    datasets = args.dataset or [
        Path("artifacts/datasets/alpaca_iex_pit.jsonl"),
        Path("artifacts/datasets/global_exchanges_ohlcv_pit.jsonl"),
    ]
    if args.dataset and any(not path.is_file() for path in datasets):
        parser.error("Every explicitly requested dataset must exist")
    if len({path.name for path in datasets}) != len(datasets):
        parser.error("Dataset filenames must be unique for separate report/checkpoint namespaces")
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
