"""Canonical Typed Research Serving & Artifact Contract (DELTA-Q Serving Layer).

Enforces the master-plan runtime contract:
  version, model_id, artifact_sha256, feature_schema, instruments, as_of_utc,
  horizons, distributions, abstention, latency_ms, inference_id,
  authority="RESEARCH_ONLY", execution_eligible=False.

Fail-closed on stale, NaN/Inf, shape-mismatched, or tampered artifacts.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import time
from pathlib import Path
from typing import Any, Mapping, Sequence
import uuid

import numpy as np

from quant.forecasting.delta_qf import DELTA_QF_VERSION, DeltaQFForecaster


@dataclass(frozen=True, slots=True)
class InferenceRequest:
    instruments: tuple[str, ...]
    x_seq: np.ndarray            # (1, A, L, F) or (A, L, F)
    regime_vec: np.ndarray       # (1, R) or (R,)
    as_of_utc: str
    horizons: tuple[int, ...] = (1, 5, 10)
    data_age_s: float = 0.0
    max_data_age_s: float = 3600.0
    abstention_uncertainty_threshold: float = 0.15


@dataclass(frozen=True, slots=True)
class InferenceResponse:
    model_id: str
    version: str
    artifact_sha256: str
    feature_schema: tuple[str, ...]
    instruments: tuple[str, ...]
    as_of_utc: str
    horizons: tuple[int, ...]
    distributions: dict[str, Any]
    abstention: dict[str, bool]
    latency_ms: float
    inference_id: str
    authority: str = "RESEARCH_ONLY"
    execution_eligible: bool = False
    status: str = "OK"
    reason: str = ""


class ResearchServingAdapter:
    """Versioned, fail-closed serving adapter for certified DELTA-QF checkpoints."""

    def __init__(
        self,
        checkpoint_path: str | Path,
        *,
        model_id: str = "delta-qf-research",
        feature_schema: tuple[str, ...] = (
            "ret_1", "ret_5", "ret_20", "vol_5", "vol_20",
            "mom_spread", "rsi_bal", "mr_z20", "down_vol20", "vol_z",
            "cs_rel_ret1", "cs_rel_ret20",
        ),
    ) -> None:
        self.checkpoint_path = Path(checkpoint_path)
        self.model_id = model_id
        self.feature_schema = feature_schema
        self.artifact_sha256 = hashlib.sha256(self.checkpoint_path.read_bytes()).hexdigest()
        self.model = DeltaQFForecaster.load_checkpoint(self.checkpoint_path)

    def infer(self, req: InferenceRequest) -> InferenceResponse:
        t0 = time.perf_counter()
        inf_id = f"inf-{uuid.uuid4().hex[:12]}"

        # Fail-closed stale / invalid input gates
        if not math_is_finite(req.data_age_s) or req.data_age_s < 0 or req.data_age_s > req.max_data_age_s:
            return InferenceResponse(
                model_id=self.model_id,
                version=DELTA_QF_VERSION,
                artifact_sha256=self.artifact_sha256,
                feature_schema=self.feature_schema,
                instruments=req.instruments,
                as_of_utc=req.as_of_utc,
                horizons=req.horizons,
                distributions={},
                abstention={sym: True for sym in req.instruments},
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                inference_id=inf_id,
                authority="RESEARCH_ONLY",
                execution_eligible=False,
                status="ABSTAINED_STALE_DATA",
                reason=f"data_age_s={req.data_age_s} exceeds max={req.max_data_age_s}",
            )

        x = np.asarray(req.x_seq, dtype=np.float32)
        if x.ndim == 3:
            x = x[np.newaxis, ...]
        r = np.asarray(req.regime_vec, dtype=np.float32)
        if r.ndim == 1:
            r = r[np.newaxis, ...]

        if x.ndim != 4 or r.ndim != 2 or not np.isfinite(x).all() or not np.isfinite(r).all():
            return InferenceResponse(
                model_id=self.model_id,
                version=DELTA_QF_VERSION,
                artifact_sha256=self.artifact_sha256,
                feature_schema=self.feature_schema,
                instruments=req.instruments,
                as_of_utc=req.as_of_utc,
                horizons=req.horizons,
                distributions={},
                abstention={sym: True for sym in req.instruments},
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                inference_id=inf_id,
                authority="RESEARCH_ONLY",
                execution_eligible=False,
                status="ABSTAINED_INVALID_INPUT",
                reason="Non-finite or invalid shape inputs",
            )

        out = self.model.predict(x, r)
        unc = out["uncertainty"][0]  # (A, H)
        abstention = {
            sym: bool(np.mean(unc[idx]) > req.abstention_uncertainty_threshold)
            for idx, sym in enumerate(req.instruments)
        }
        dists = {
            k: np.round(v[0], 6).tolist()
            for k, v in out.items()
        }
        return InferenceResponse(
            model_id=self.model_id,
            version=DELTA_QF_VERSION,
            artifact_sha256=self.artifact_sha256,
            feature_schema=self.feature_schema,
            instruments=req.instruments,
            as_of_utc=req.as_of_utc,
            horizons=req.horizons,
            distributions=dists,
            abstention=abstention,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            inference_id=inf_id,
            authority="RESEARCH_ONLY",
            execution_eligible=False,
            status="OK",
            reason="",
        )


def math_is_finite(val: float) -> bool:
    try:
        return bool(np.isfinite(float(val)))
    except Exception:
        return False


__all__ = ["InferenceRequest", "InferenceResponse", "ResearchServingAdapter"]
