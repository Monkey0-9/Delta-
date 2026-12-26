"""DELTA OS — Gated Self-Learning Layer for Multi-Model Financial Intelligence.

Wires online forecast tracking, regime-conditioned multiplicative-weights (Hedge)
ensembling, error-drift detection, gated neural fine-tuning, ClosedLoopLedger
experience memory, and optional tamper-evident SQLite outcome logging.

NON-NEGOTIABLE INVARIANT:
Strictly analytical (`execution_eligible = False`). Self-learning never promotes
a degraded checkpoint and never holds order-entry or risk-override authority.
"""
from __future__ import annotations

from collections import deque
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
import math
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

import numpy as np

from learning.cli_outcome_store import append_outcome
from learning.closed_loop import ClosedLoopLedger


@dataclass(frozen=True, slots=True)
class AdaptationRecord:
    timestamp_utc: str
    model_name: str
    regime: str
    baseline_val_mse: float
    candidate_val_mse: float
    promoted: bool
    reason: str


class SelfLearningLayer:
    """Online regime-conditioned self-learning & gated adaptation controller."""

    def __init__(
        self,
        model_names: list[str] | tuple[str, ...],
        *,
        eta: float = 0.75,
        min_weight: float = 0.05,
        window_size: int = 50,
        drift_ratio: float = 1.25,
        adapt_every: int = 20,
        ledger: ClosedLoopLedger | None = None,
        outcome_ledger_path: str | Path | None = None,
    ) -> None:
        if not model_names:
            raise ValueError("model_names must be non-empty")
        if not math.isfinite(eta) or eta <= 0:
            raise ValueError("eta must be finite and positive")
        if not 0.0 <= min_weight < 1.0 / len(model_names):
            raise ValueError("min_weight must be in [0, 1/n_models)")
        if window_size < 5 or adapt_every < 1:
            raise ValueError("window_size >= 5 and adapt_every >= 1 required")

        self.model_names = tuple(model_names)
        self.eta = float(eta)
        self.min_weight = float(min_weight)
        self.window_size = int(window_size)
        self.drift_ratio = float(drift_ratio)
        self.adapt_every = int(adapt_every)
        self.ledger = ledger if ledger is not None else ClosedLoopLedger()
        self.outcome_ledger_path = Path(outcome_ledger_path) if outcome_ledger_path else None
        self.execution_eligible: bool = False

        # Uniform initialization until validation/online evidence arrives
        n = len(self.model_names)
        self._global_weights: dict[str, float] = {m: 1.0 / n for m in self.model_names}
        self._regime_weights: dict[str, dict[str, float]] = {}
        self._model_errors: dict[str, deque[float]] = {m: deque(maxlen=window_size) for m in self.model_names}
        self._ensemble_errors: deque[float] = deque(maxlen=window_size)
        self._persistence_errors: deque[float] = deque(maxlen=window_size)
        self._baseline_mse: Optional[float] = None
        self._obs_count: int = 0
        self._since_last_adapt: int = 0
        self.adaptations: list[AdaptationRecord] = []

    def seed_weights_from_validation(self, val_mses: Mapping[str, float], temperature: float = 1.0) -> dict[str, float]:
        """Initialize global weights using inverse-validation-MSE softmax."""
        from quant.forecasting.deep import ensemble_validation_weights

        subset = {m: float(val_mses[m]) for m in self.model_names if m in val_mses}
        if not subset:
            return dict(self._global_weights)
        raw = ensemble_validation_weights(subset, temperature=temperature)
        self._global_weights = self._floor_and_normalize(raw)
        if self._baseline_mse is None:
            self._baseline_mse = float(sum(self._global_weights[m] * subset.get(m, 0.0) for m in self.model_names))
        return dict(self._global_weights)

    def _floor_and_normalize(self, weights: Mapping[str, float]) -> dict[str, float]:
        n = len(self.model_names)
        floored = {m: max(self.min_weight, float(weights.get(m, 1.0 / n))) for m in self.model_names}
        total = sum(floored.values()) or 1.0
        return {m: w / total for m, w in floored.items()}

    def get_weights(self, regime: str = "global") -> dict[str, float]:
        """Return normalized model weights for the given regime (blended with global prior)."""
        if regime != "global" and regime in self._regime_weights:
            rw = self._regime_weights[regime]
            blended = {m: 0.65 * rw[m] + 0.35 * self._global_weights[m] for m in self.model_names}
            return self._floor_and_normalize(blended)
        return dict(self._global_weights)

    def _hedge_update(self, weights: dict[str, float], squared_errors: Mapping[str, float]) -> dict[str, float]:
        vals = [squared_errors[m] for m in self.model_names if m in squared_errors]
        if not vals:
            return weights
        scale = max(float(np.median(vals)), 1e-12)
        updated: dict[str, float] = {}
        for m in self.model_names:
            err = squared_errors.get(m)
            if err is None or not math.isfinite(err):
                updated[m] = weights[m]
            else:
                rel_loss = min(10.0, max(0.0, err / scale))
                updated[m] = weights[m] * math.exp(-self.eta * rel_loss)
        return self._floor_and_normalize(updated)

    def record_forecast_outcome(
        self,
        *,
        symbol: str,
        predictions: Mapping[str, float],
        actual: float,
        previous: float,
        regime: str = "normal",
        decision_id: str | None = None,
        data_valid: bool = True,
    ) -> dict[str, Any]:
        """Record realized outcome, update Hedge weights, and log to ClosedLoopLedger."""
        if not (math.isfinite(actual) and math.isfinite(previous)):
            raise ValueError("actual and previous must be finite")
        clean_preds = {m: float(v) for m, v in predictions.items() if m in self.model_names and math.isfinite(float(v))}
        if not clean_preds:
            raise ValueError("predictions must contain at least one finite model forecast")

        sq_errors = {m: (pred - actual) ** 2 for m, pred in clean_preds.items()}
        weights_before = self.get_weights(regime)
        w_sum = sum(weights_before[m] for m in clean_preds) or 1.0
        ensemble_pred = sum(weights_before[m] * clean_preds[m] for m in clean_preds) / w_sum
        ens_err = (ensemble_pred - actual) ** 2
        pers_err = (previous - actual) ** 2

        for m, e in sq_errors.items():
            self._model_errors[m].append(e)
        self._ensemble_errors.append(ens_err)
        self._persistence_errors.append(pers_err)
        self._obs_count += 1
        self._since_last_adapt += 1

        # Update global and regime-conditioned Hedge weights
        self._global_weights = self._hedge_update(self._global_weights, sq_errors)
        reg_prior = self._regime_weights.get(regime, dict(self._global_weights))
        self._regime_weights[regime] = self._hedge_update(reg_prior, sq_errors)

        exp_ret = (ensemble_pred - previous) / max(abs(previous), 1e-9)
        act_ret = (actual - previous) / max(abs(previous), 1e-9)
        failure_rec, exp_rec = self.ledger.record_trade_outcome(
            decision_id=decision_id,
            instrument=symbol,
            horizon="1bar",
            regime=regime,
            expected_return=Decimal(f"{exp_ret:.8f}"),
            actual_return=Decimal(f"{act_ret:.8f}"),
            data_valid=data_valid,
            predicted_regime=regime,
            realized_regime=regime,
            model_version="unified_self_learning_v1",
            confidence=Decimal("0.5"),
        )
        if self.outcome_ledger_path is not None:
            append_outcome(
                {
                    "decision_id": exp_rec.decision_id,
                    "instrument": symbol,
                    "horizon": "1bar",
                    "regime": regime,
                    "expected_return": f"{exp_ret:.8f}",
                    "actual_return": f"{act_ret:.8f}",
                    "failure_type": failure_rec.failure_type.value,
                    "lesson": exp_rec.lesson,
                    "model_version": "unified_self_learning_v1",
                    "evidence_status": "MANUAL_UNVERIFIED",
                    "promotion_eligible": False,
                },
                path=self.outcome_ledger_path,
            )

        drift = self.drift_status()
        return {
            "symbol": symbol,
            "regime": regime,
            "ensemble_prediction": ensemble_pred,
            "actual": actual,
            "ensemble_sq_error": ens_err,
            "persistence_sq_error": pers_err,
            "updated_weights": self.get_weights(regime),
            "drift_detected": drift["drift_detected"],
            "obs_count": self._obs_count,
            "execution_eligible": False,
        }

    def drift_status(self) -> dict[str, Any]:
        """Detect rolling forecast degradation vs persistence and initial validation baseline."""
        if len(self._ensemble_errors) < 5:
            return {
                "drift_detected": False,
                "rolling_ensemble_mse": None,
                "rolling_persistence_mse": None,
                "baseline_mse": self._baseline_mse,
                "samples": len(self._ensemble_errors),
            }
        ens_mse = float(np.mean(self._ensemble_errors))
        pers_mse = float(np.mean(self._persistence_errors))
        vs_pers = pers_mse > 0 and ens_mse > self.drift_ratio * pers_mse
        vs_base = self._baseline_mse is not None and self._baseline_mse > 0 and ens_mse > 1.5 * self._baseline_mse
        return {
            "drift_detected": bool(vs_pers or vs_base),
            "rolling_ensemble_mse": ens_mse,
            "rolling_persistence_mse": pers_mse,
            "baseline_mse": self._baseline_mse,
            "samples": len(self._ensemble_errors),
        }

    def maybe_adapt_models(
        self,
        models: Mapping[str, Any],
        series: np.ndarray,
        *,
        regime: str = "normal",
        epochs: int = 5,
        lr_scale: float = 0.25,
        val_frac: float = 0.2,
        force: bool = False,
    ) -> list[AdaptationRecord]:
        """Gated online fine-tuning: promote candidate ONLY if validation MSE strictly improves."""
        drift = self.drift_status()["drift_detected"]
        if not force and not drift and self._since_last_adapt < self.adapt_every:
            return []

        arr = np.asarray(series, dtype=np.float64)
        cut = int(len(arr) * (1.0 - val_frac))
        if cut < 15 or len(arr) - cut < 4:
            return []
        train_slice = arr[:cut]
        val_slice = arr[cut:]

        records: list[AdaptationRecord] = []
        now_utc = datetime.now(timezone.utc).isoformat()
        for name, model in models.items():
            if not hasattr(model, "fine_tune") or not hasattr(model, "predict_history"):
                continue
            lookback = getattr(model, "_lookback", 10)
            if len(train_slice) <= lookback:
                continue
            ctx = train_slice[-lookback:]
            try:
                base_preds = model.predict_history(arr, start=cut)
                base_mse = float(np.mean((base_preds - val_slice) ** 2))
                candidate = copy.deepcopy(model)
                candidate.fine_tune(
                    train_slice,
                    epochs=epochs,
                    lr_scale=lr_scale,
                    validation_series=val_slice,
                    validation_context=ctx,
                )
                cand_preds = candidate.predict_history(arr, start=cut)
                cand_mse = float(np.mean((cand_preds - val_slice) ** 2))
            except Exception as exc:
                rec = AdaptationRecord(
                    timestamp_utc=now_utc,
                    model_name=name,
                    regime=regime,
                    baseline_val_mse=float("nan"),
                    candidate_val_mse=float("nan"),
                    promoted=False,
                    reason=f"adaptation_error:{exc}",
                )
                self.adaptations.append(rec)
                records.append(rec)
                continue

            improved = math.isfinite(cand_mse) and cand_mse < base_mse
            if improved:
                # Copy promoted weights into live model instance in-place
                for live_mod, cand_mod in zip(model._modules(), candidate._modules()):
                    live_mod.load_state_dict(cand_mod.state_dict())
                model.validation_mse_ = candidate.validation_mse_
                model.history_ = candidate.history_
                model.best_epoch_ = candidate.best_epoch_
            rec = AdaptationRecord(
                timestamp_utc=now_utc,
                model_name=name,
                regime=regime,
                baseline_val_mse=base_mse,
                candidate_val_mse=cand_mse,
                promoted=improved,
                reason="promoted_lower_val_mse" if improved else "rejected_no_val_improvement",
            )
            self.adaptations.append(rec)
            records.append(rec)

        self._since_last_adapt = 0
        return records

    def summary(self) -> dict[str, Any]:
        """Return self-learning telemetry summary."""
        promoted = sum(1 for r in self.adaptations if r.promoted)
        return {
            "observations_learned": self._obs_count,
            "global_weights": dict(self._global_weights),
            "regimes_tracked": sorted(self._regime_weights.keys()),
            "drift": self.drift_status(),
            "adaptations_total": len(self.adaptations),
            "adaptations_promoted": promoted,
            "ledger_experiences": len(self.ledger.get_experiences()),
            "execution_eligible": False,
        }


__all__ = ["AdaptationRecord", "SelfLearningLayer"]
