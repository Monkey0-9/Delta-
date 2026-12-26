"""Train and evaluate Probabilistic World Model (MarkovSwitchingModel) on global PIT series."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from finance_model.evaluation.global_forecasters import load_market_histories
from world_model.probabilistic_world import (
    MarkovSwitchingModel,
    MertonJumpDiffusion,
    StatisticalJumpModel,
    StudentTHMM,
)


def _single_regime_ll(train_rets: list[float], test_rets: list[float]) -> float:
    m = sum(train_rets) / len(train_rets)
    v = sum((x - m) ** 2 for x in train_rets) / len(train_rets)
    s = math.sqrt(max(v, 1e-10))
    return sum(MarkovSwitchingModel._logN(x, m, s) for x in test_rets)


def evaluate_world_model(dataset_path: Path, n_states: int = 3, iters: int = 15) -> dict:
    groups, digest = load_market_histories(dataset_path)
    report: dict[str, dict] = {
        "dataset_sha256": digest,
        "model": "MarkovSwitchingModel",
        "n_states": n_states,
        "execution_eligible": False,
        "instruments": {},
    }
    wins = 0
    total = 0
    for (venue, instrument), rows in groups.items():
        closes = [float(r["close"]) for r in rows]
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        train_end = int(len(rets) * 0.6)
        val_end = int(len(rets) * 0.8)
        train_r = rets[:train_end]
        val_r = rets[train_end:val_end]
        test_r = rets[val_end:]

        msm = MarkovSwitchingModel(n_states=n_states, seed=7).fit(train_r, iters=iters)
        # Causal filtering up to val_end to seed belief without peeking at test
        filtered_tv = msm.filter(train_r + val_r)
        belief_at_test_start = filtered_tv[-1]

        test_ll_msm = msm.log_likelihood(test_r, initial_belief=belief_at_test_start)
        test_ll_base = _single_regime_ll(train_r + val_r, test_r)

        t_hmm = StudentTHMM(n_states=n_states, df=5.0, seed=7).fit(train_r, iters=max(iters, 20))
        t_belief = t_hmm.filter(train_r + val_r)[-1]
        test_ll_thmm = t_hmm.log_likelihood(test_r, initial_belief=t_belief)

        mjd = MertonJumpDiffusion().fit(train_r, iters=max(iters, 20))
        test_ll_mjd = mjd.log_likelihood(test_r)

        sjm = StatisticalJumpModel(n_states=n_states, jump_penalty=25.0).fit(train_r, iters=iters)
        sjm_test_labels = sjm.predict_online(test_r)
        sjm_jumps = sum(1 for i in range(1, len(sjm_test_labels)) if sjm_test_labels[i] != sjm_test_labels[i - 1])

        best_oos_ll = max(test_ll_msm, test_ll_thmm, test_ll_mjd)
        beats_gaussian = best_oos_ll > test_ll_base
        wins += int(beats_gaussian)
        total += 1
        report["instruments"][f"{venue}:{instrument}"] = {
            "venue": venue,
            "instrument_id": instrument,
            "currency": rows[0]["currency"],
            "train_bars": len(train_r),
            "val_bars": len(val_r),
            "test_bars": len(test_r),
            "regime_means": [round(x, 6) for x in msm.means],
            "regime_vols": [round(x, 6) for x in msm.vols],
            "stationary_probs": [round(x, 4) for x in msm.stationary()],
            "test_log_likelihood_msm": round(test_ll_msm, 4),
            "test_log_likelihood_student_t_hmm": round(test_ll_thmm, 4),
            "test_log_likelihood_merton_jump": round(test_ll_mjd, 4),
            "merton_jump_intensity": round(mjd.jump_intensity, 4),
            "sjm_test_jumps": sjm_jumps,
            "test_log_likelihood_gaussian_baseline": round(test_ll_base, 4),
            "oos_ll_gain": round(best_oos_ll - test_ll_base, 4),
            "beats_single_regime_oos": beats_gaussian,
        }
    report["summary"] = {
        "instruments_evaluated": total,
        "beats_single_regime_gaussian_count": wins,
        "win_rate": round(wins / max(total, 1), 4),
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("artifacts/datasets/global_exchanges_pit.jsonl"))
    parser.add_argument("--output", type=Path, default=Path("artifacts/world_model_global_eval.json"))
    parser.add_argument("--n-states", type=int, default=3)
    parser.add_argument("--iters", type=int, default=15)
    args = parser.parse_args()
    rep = evaluate_world_model(args.dataset, n_states=args.n_states, iters=args.iters)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(rep, indent=2), encoding="utf-8")
    print(json.dumps(rep["summary"], indent=2))


if __name__ == "__main__":
    main()
