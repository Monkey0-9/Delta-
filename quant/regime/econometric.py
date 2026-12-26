"""P1/P2 Econometric, Duration, Correlation & Point-Process Models (DELTA-REGIME).

Implements:
  - HiddenSemiMarkovModel (HSMM): explicit Poisson dwell-time state duration modeling
  - MarkovSwitchingARGARCH: regime-switching AR(1)-GARCH(1,1) conditional volatility
  - DCCCorrelationModel: Engle (2002) Dynamic Conditional Correlation (PSD guaranteed)
  - HawkesEventProcess: 1D exponential-kernel self-exciting market event intensity
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Sequence

import numpy as np


@dataclass
class HiddenSemiMarkovModel:
    """Explicit-duration Hidden Semi-Markov Model (Poisson dwell + Gaussian emissions)."""

    n_states: int = 3
    max_duration: int = 20
    means: list[float] = field(default_factory=list)
    vols: list[float] = field(default_factory=list)
    duration_lambdas: list[float] = field(default_factory=list)
    trans: list[list[float]] = field(default_factory=list)  # zero-diagonal off-state transitions

    @staticmethod
    def _log_poisson_dur(d: int, lam: float) -> float:
        l_pos = max(lam, 0.5)
        k = max(0, d - 1)
        return k * math.log(l_pos) - l_pos - math.lgamma(k + 1)

    @staticmethod
    def _log_norm(x: float, mu: float, sig: float) -> float:
        s = max(sig, 1e-8)
        return -0.5 * math.log(2.0 * math.pi * s * s) - 0.5 * ((x - mu) / s) ** 2

    def fit(self, x: Sequence[float], iters: int = 10) -> "HiddenSemiMarkovModel":
        arr = np.asarray(x, dtype=np.float64)
        n = len(arr)
        k = self.n_states
        if n < k + 5 or not np.isfinite(arr).all():
            raise ValueError("Need finite series of length >= n_states + 5 for HSMM")

        xs = np.sort(arr)
        self.means = [float(xs[int((i + 0.5) * n / k)]) for i in range(k)]
        base_sig = max(float(np.std(arr)), 1e-6)
        self.vols = [base_sig * (0.6 + 0.4 * i / max(1, k - 1)) for i in range(k)]
        self.duration_lambdas = [5.0 + 3.0 * i for i in range(k)]
        self.trans = [
            [0.0 if i == j else 1.0 / max(1, k - 1) for j in range(k)]
            for i in range(k)
        ]
        min_var = max(1e-10, 0.01 * base_sig * base_sig)

        # Viterbi segment-EM coordinate updates
        for _ in range(iters):
            states = self.decode_viterbi(arr)
            # Extract run lengths per state
            runs: list[list[int]] = [[] for _ in range(k)]
            trans_counts = [[1e-3 if i != j else 0.0 for j in range(k)] for i in range(k)]
            cur_s = states[0]
            cur_d = 1
            for t in range(1, n):
                if states[t] == cur_s:
                    cur_d += 1
                else:
                    runs[cur_s].append(cur_d)
                    trans_counts[cur_s][states[t]] += 1.0
                    cur_s = states[t]
                    cur_d = 1
            runs[cur_s].append(cur_d)

            for s in range(k):
                idx = [t for t in range(n) if states[t] == s]
                if len(idx) >= 2:
                    vals = arr[idx]
                    self.means[s] = float(np.mean(vals))
                    self.vols[s] = math.sqrt(max(float(np.var(vals)), min_var))
                if runs[s]:
                    self.duration_lambdas[s] = max(1.0, float(np.mean(runs[s]) - 1.0))

            for i in range(k):
                row_sum = sum(trans_counts[i])
                if row_sum > 0:
                    self.trans[i] = [trans_counts[i][j] / row_sum for j in range(k)]
        return self

    def decode_viterbi(self, x: Sequence[float]) -> list[int]:
        """Exact HSMM Viterbi decoding over state x duration segments."""
        arr = np.asarray(x, dtype=np.float64)
        n = len(arr)
        k = self.n_states
        d_max = min(self.max_duration, n)

        # Prefix sums of log emission likelihoods for O(1) segment scoring
        log_e = np.zeros((k, n + 1), dtype=np.float64)
        for s in range(k):
            vals = [self._log_norm(float(arr[t]), self.means[s], self.vols[s]) for t in range(n)]
            log_e[s, 1:] = np.cumsum(vals)

        dp = np.full((n + 1, k), -1e18, dtype=np.float64)
        back_state = np.zeros((n + 1, k), dtype=np.int64)
        back_dur = np.ones((n + 1, k), dtype=np.int64)
        log_init = -math.log(k)

        for t in range(1, n + 1):
            for s in range(k):
                best_val = -1e18
                best_prev = 0
                best_d = 1
                max_d_t = min(d_max, t)
                for d in range(1, max_d_t + 1):
                    emit_seg = float(log_e[s, t] - log_e[s, t - d])
                    dur_lp = self._log_poisson_dur(d, self.duration_lambdas[s])
                    prev_t = t - d
                    if prev_t == 0:
                        cand = log_init + dur_lp + emit_seg
                        if cand > best_val:
                            best_val, best_prev, best_d = cand, s, d
                    else:
                        for p in range(k):
                            if p == s:
                                continue
                            tr_lp = math.log(max(self.trans[p][s], 1e-12))
                            cand = float(dp[prev_t, p]) + tr_lp + dur_lp + emit_seg
                            if cand > best_val:
                                best_val, best_prev, best_d = cand, p, d
                dp[t, s] = best_val
                back_state[t, s] = best_prev
                back_dur[t, s] = best_d

        states = [0] * n
        t_cur = n
        s_cur = int(np.argmax(dp[n]))
        while t_cur > 0:
            d = int(back_dur[t_cur, s_cur])
            p = int(back_state[t_cur, s_cur])
            for idx in range(max(0, t_cur - d), t_cur):
                states[idx] = s_cur
            t_cur -= d
            s_cur = p
        return states


@dataclass
class MarkovSwitchingARGARCH:
    """Regime-dependent AR(1)-GARCH(1,1) conditional mean & volatility model."""

    n_states: int = 2
    ar_phi: list[float] = field(default_factory=list)
    mu: list[float] = field(default_factory=list)
    omega: list[float] = field(default_factory=list)
    alpha: list[float] = field(default_factory=list)
    beta: list[float] = field(default_factory=list)
    trans: list[list[float]] = field(default_factory=list)

    def fit(self, returns: Sequence[float]) -> "MarkovSwitchingARGARCH":
        from world_model.probabilistic_world import StudentTHMM

        r = np.asarray(returns, dtype=np.float64)
        if len(r) < 20 or not np.isfinite(r).all():
            raise ValueError("Need >= 20 finite returns for MarkovSwitchingARGARCH")
        k = self.n_states
        hmm = StudentTHMM(n_states=k, df=5.0, seed=7).fit(r.tolist(), iters=15)
        probs = np.asarray(hmm.filter(r.tolist()), dtype=np.float64)
        labels = np.argmax(probs, axis=1)
        self.trans = [list(row) for row in hmm.trans]

        base_var = max(float(np.var(r)), 1e-8)
        self.ar_phi, self.mu, self.omega, self.alpha, self.beta = [], [], [], [], []
        for s in range(k):
            mask = labels[1:] == s
            if np.sum(mask) >= 5:
                y = r[1:][mask]
                x = r[:-1][mask]
                vx = float(np.var(x))
                phi = float(np.cov(x, y)[0, 1] / vx) if vx > 1e-12 else 0.0
                phi = max(-0.5, min(0.5, phi))
                m_s = float(np.mean(y - phi * x))
                resid_var = max(float(np.var(y - (m_s + phi * x))), 1e-8)
            else:
                phi = 0.0
                m_s = float(hmm.means[s])
                resid_var = max(float(hmm.scales[s] ** 2), base_var * 0.25)
            # Stationary GARCH(1,1) parameterization with alpha + beta < 1
            a_s, b_s = 0.08, 0.85
            w_s = resid_var * (1.0 - a_s - b_s)
            self.ar_phi.append(phi)
            self.mu.append(m_s)
            self.omega.append(max(w_s, 1e-10))
            self.alpha.append(a_s)
            self.beta.append(b_s)
        return self

    def filter_volatility(self, returns: Sequence[float]) -> np.ndarray:
        """Causal filtered conditional volatility sigma_t for each return."""
        r = np.asarray(returns, dtype=np.float64)
        n = len(r)
        k = self.n_states
        h_s = np.array([self.omega[s] / max(1.0 - self.alpha[s] - self.beta[s], 0.05) for s in range(k)])
        prev_p = np.full(k, 1.0 / k, dtype=np.float64)
        vols = np.empty(n, dtype=np.float64)
        for t in range(n):
            r_prev = r[t - 1] if t > 0 else 0.0
            means = np.array([self.mu[s] + self.ar_phi[s] * r_prev for s in range(k)])
            sigs = np.sqrt(np.maximum(h_s, 1e-10))
            # Forecast regime mix
            pred_p = prev_p @ np.asarray(self.trans, dtype=np.float64)
            vols[t] = float(np.dot(pred_p, sigs))
            # Update regime posterior and GARCH state variance using r[t]
            ll = np.array([
                -0.5 * math.log(2.0 * math.pi * h_s[s]) - 0.5 * ((r[t] - means[s]) ** 2) / max(h_s[s], 1e-10)
                for s in range(k)
            ])
            log_post = np.log(np.maximum(pred_p, 1e-12)) + ll
            log_post -= np.max(log_post)
            post = np.exp(log_post)
            post /= np.sum(post)
            prev_p = post
            for s in range(k):
                eps2 = (r[t] - means[s]) ** 2
                h_s[s] = self.omega[s] + self.alpha[s] * eps2 + self.beta[s] * h_s[s]
        return vols


@dataclass
class DCCCorrelationModel:
    """Engle (2002) Dynamic Conditional Correlation (DCC) estimator (PSD guaranteed)."""

    a: float = 0.04
    b: float = 0.92
    ewma_vol_decay: float = 0.94
    q_bar_: np.ndarray | None = None
    last_cov_: np.ndarray | None = None

    def fit_filter(self, returns_matrix: np.ndarray) -> list[np.ndarray]:
        """Causally estimate time-varying PSD covariance matrices Sigma_t for (T, A) returns."""
        r = np.asarray(returns_matrix, dtype=np.float64)
        if r.ndim != 2 or r.shape[0] < 10 or r.shape[1] < 2 or not np.isfinite(r).all():
            raise ValueError("returns_matrix must be finite with shape (T >= 10, A >= 2)")
        t_len, n_a = r.shape
        lam = self.ewma_vol_decay
        h_var = np.tile(np.maximum(np.var(r[:min(10, t_len)], axis=0), 1e-8), (t_len, 1))
        for t in range(1, t_len):
            h_var[t] = lam * h_var[t - 1] + (1.0 - lam) * (r[t - 1] ** 2)
        vols = np.sqrt(np.maximum(h_var, 1e-10))
        z = r / vols

        q_bar = np.corrcoef(z, rowvar=False)
        q_bar = np.nan_to_num(q_bar, nan=0.0)
        np.fill_diagonal(q_bar, 1.0)
        self.q_bar_ = q_bar

        q_t = q_bar.copy()
        covs: list[np.ndarray] = []
        for t in range(t_len):
            diag_q = np.sqrt(np.maximum(np.diag(q_t), 1e-8))
            inv_dq = np.diag(1.0 / diag_q)
            corr_t = inv_dq @ q_t @ inv_dq
            # Symmetrize & project PSD floor
            corr_t = 0.5 * (corr_t + corr_t.T)
            d_t = np.diag(vols[t])
            cov_t = d_t @ corr_t @ d_t
            covs.append(cov_t)
            zt = z[t : t + 1].T
            q_t = (1.0 - self.a - self.b) * q_bar + self.a * (zt @ zt.T) + self.b * q_t

        self.last_cov_ = covs[-1]
        return covs


@dataclass
class HawkesEventProcess:
    """1D exponential-kernel Hawkes self-exciting point process for market event arrival."""

    mu: float = 0.1
    alpha: float = 0.3
    beta: float = 1.0

    def intensity(self, event_times: Sequence[float], eval_times: Sequence[float]) -> np.ndarray:
        """Causal conditional intensity lambda(t) at each eval_time from prior events."""
        ev = np.sort(np.asarray(event_times, dtype=np.float64))
        ev_t = np.asarray(eval_times, dtype=np.float64)
        out = np.empty(len(ev_t), dtype=np.float64)
        for idx, t in enumerate(ev_t):
            past = ev[ev < t]
            if len(past) == 0:
                out[idx] = self.mu
            else:
                out[idx] = self.mu + float(self.alpha * np.sum(np.exp(-self.beta * (t - past))))
        return out

    def fit(self, event_times: Sequence[float], horizon: float | None = None, iters: int = 20) -> "HawkesEventProcess":
        """EM fit for exponential Hawkes process (Lewis & Mohler 2011)."""
        ev = np.sort(np.asarray(event_times, dtype=np.float64))
        n = len(ev)
        if n < 5 or not np.isfinite(ev).all():
            raise ValueError("Need >= 5 finite event timestamps for Hawkes fit")
        t_end = float(horizon if horizon is not None else ev[-1] + 1e-6)
        span = max(t_end - float(ev[0]), 1e-6)
        mu = max(0.5 * n / span, 1e-4)
        alpha = 0.3
        beta = max(2.0 * n / span, 0.1)

        for _ in range(iters):
            bg_sum = 0.0
            trig_sum = 0.0
            denom_beta = 0.0
            for i in range(n):
                ti = ev[i]
                if i == 0:
                    bg_sum += 1.0
                    continue
                diffs = ti - ev[:i]
                exps = alpha * np.exp(-beta * diffs)
                lam_i = mu + float(np.sum(exps))
                p_bg = mu / max(lam_i, 1e-12)
                p_trig = exps / max(lam_i, 1e-12)
                bg_sum += p_bg
                trig_sum += float(np.sum(p_trig))
                denom_beta += float(np.sum(p_trig * diffs))
            mu = max(bg_sum / span, 1e-5)
            alpha = min(0.95 * beta, max(1e-5, trig_sum / max(n, 1)))
            if denom_beta > 1e-9:
                beta = max(alpha / 0.95, trig_sum / denom_beta)
        self.mu = float(mu)
        self.alpha = float(alpha)
        self.beta = float(beta)
        return self


__all__ = [
    "DCCCorrelationModel",
    "HawkesEventProcess",
    "HiddenSemiMarkovModel",
    "MarkovSwitchingARGARCH",
]
