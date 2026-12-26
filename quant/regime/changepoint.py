"""Bayesian Online Change Point Detection (BOCPD, Adams & MacKay 2007).

Maintains a conjugate Normal-Inverse-Gamma posterior over run length r_t
with a constant hazard rate h = 1 / expected_run_length. Strictly causal:
output at index t depends only on observations x[:t+1].
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

import numpy as np


@dataclass(frozen=True, slots=True)
class BOCPDResult:
    changepoint_probs: np.ndarray
    expected_run_lengths: np.ndarray
    map_run_lengths: np.ndarray


class BayesianOnlineChangePointDetector:
    """Conjugate Normal-Inverse-Gamma Bayesian Online Change Point Detector."""

    def __init__(
        self,
        *,
        hazard_rate: float = 1.0 / 50.0,
        mu0: float = 0.0,
        kappa0: float = 0.1,
        alpha0: float = 2.0,
        beta0: float = 1.0,
        max_run_length: int = 250,
    ) -> None:
        if not 0.0 < hazard_rate < 1.0:
            raise ValueError("hazard_rate must be in (0, 1)")
        if kappa0 <= 0 or alpha0 <= 0 or beta0 <= 0 or max_run_length < 5:
            raise ValueError("NIG prior parameters must be positive and max_run_length >= 5")
        self.hazard = float(hazard_rate)
        self.mu0 = float(mu0)
        self.kappa0 = float(kappa0)
        self.alpha0 = float(alpha0)
        self.beta0 = float(beta0)
        self.max_run_length = int(max_run_length)

    @staticmethod
    def _student_t_pdf(x: float, mu: float, kappa: float, alpha: float, beta: float) -> float:
        df = 2.0 * alpha
        scale2 = beta * (kappa + 1.0) / (alpha * kappa)
        scale2 = max(scale2, 1e-12)
        z2 = ((x - mu) ** 2) / scale2
        log_c = (
            math.lgamma(0.5 * (df + 1.0))
            - math.lgamma(0.5 * df)
            - 0.5 * math.log(df * math.pi * scale2)
        )
        log_p = log_c - 0.5 * (df + 1.0) * math.log1p(z2 / df)
        return math.exp(max(log_p, -700.0))

    def detect(self, series: Sequence[float]) -> BOCPDResult:
        """Run strictly causal online changepoint detection on 1D observations."""
        arr = np.asarray(series, dtype=np.float64)
        if arr.ndim != 1 or len(arr) == 0 or not np.isfinite(arr).all():
            raise ValueError("series must be a non-empty finite 1D sequence")

        n = len(arr)
        cp_probs = np.zeros(n, dtype=np.float64)
        exp_rl = np.zeros(n, dtype=np.float64)
        map_rl = np.zeros(n, dtype=np.int64)

        # Sufficient statistics for each active run length r = 0, 1, ...
        mu_params = np.array([self.mu0], dtype=np.float64)
        kappa_params = np.array([self.kappa0], dtype=np.float64)
        alpha_params = np.array([self.alpha0], dtype=np.float64)
        beta_params = np.array([self.beta0], dtype=np.float64)
        run_probs = np.array([1.0], dtype=np.float64)

        for t, x in enumerate(arr):
            x_f = float(x)
            pred_probs = np.array(
                [
                    self._student_t_pdf(
                        x_f,
                        float(mu_params[r]),
                        float(kappa_params[r]),
                        float(alpha_params[r]),
                        float(beta_params[r]),
                    )
                    for r in range(len(run_probs))
                ],
                dtype=np.float64,
            )

            growth_probs = run_probs * pred_probs * (1.0 - self.hazard)
            cp_prob = float(np.sum(run_probs * pred_probs * self.hazard))

            new_probs = np.empty(len(run_probs) + 1, dtype=np.float64)
            new_probs[0] = cp_prob
            new_probs[1:] = growth_probs

            if len(new_probs) > self.max_run_length:
                tail_mass = float(np.sum(new_probs[self.max_run_length - 1 :]))
                new_probs = new_probs[: self.max_run_length]
                new_probs[-1] = tail_mass

            tot = float(np.sum(new_probs))
            if tot <= 0.0 or not math.isfinite(tot):
                new_probs = np.zeros_like(new_probs)
                new_probs[0] = 1.0
            else:
                new_probs /= tot

            cp_probs[t] = float(new_probs[0])
            r_idx = np.arange(len(new_probs), dtype=np.float64)
            exp_rl[t] = float(np.sum(r_idx * new_probs))
            map_rl[t] = int(np.argmax(new_probs))

            # Conjugate NIG posterior update for grown run lengths + fresh prior at r=0
            k_new = kappa_params + 1.0
            m_new = (kappa_params * mu_params + x_f) / k_new
            a_new = alpha_params + 0.5
            b_new = beta_params + 0.5 * (kappa_params * ((x_f - mu_params) ** 2) / k_new)

            mu_params = np.concatenate([[self.mu0], m_new])[: len(new_probs)]
            kappa_params = np.concatenate([[self.kappa0], k_new])[: len(new_probs)]
            alpha_params = np.concatenate([[self.alpha0], a_new])[: len(new_probs)]
            beta_params = np.concatenate([[self.beta0], b_new])[: len(new_probs)]
            run_probs = new_probs

        return BOCPDResult(
            changepoint_probs=cp_probs,
            expected_run_lengths=exp_rl,
            map_run_lengths=map_rl,
        )


__all__ = ["BOCPDResult", "BayesianOnlineChangePointDetector"]
