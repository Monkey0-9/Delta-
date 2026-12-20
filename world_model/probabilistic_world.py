"""P4 — Probabilistic World Model (W132).

Observed data -> latent state -> HMM/Markov-switching -> Kalman/state-space ->
Bayesian state estimation -> transition probability -> future regime
distribution -> regime-conditional alpha -> portfolio decision.

Regime classification != world model: this module represents UNCERTAINTY
over latent state and its evolution (full predictive distribution).
Deterministic given seed; pure python (no sklearn/hmmlearn dependency).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field


def _xorshift(state: int) -> int:
    x = state & 0xFFFFFFFF or 1
    x ^= (x << 13) & 0xFFFFFFFF
    x ^= x >> 17
    x ^= (x << 5) & 0xFFFFFFFF
    return x


def _logsumexp(vals: list[float]) -> float:
    m = max(vals)
    if not math.isfinite(m):
        return m
    return m + math.log(sum(math.exp(v - m) for v in vals))


@dataclass
class MarkovSwitchingModel:
    """Discrete latent regime with Gaussian emissions; log-space Baum-Welch (deterministic)."""

    n_states: int = 3
    seed: int = 7
    trans: list[list[float]] = field(default_factory=list)
    means: list[float] = field(default_factory=list)
    vols: list[float] = field(default_factory=list)

    def fit(self, x: list[float], iters: int = 12) -> "MarkovSwitchingModel":
        k = self.n_states
        n = len(x)
        if n < k + 1:
            raise ValueError("not enough observations")
        if any(not math.isfinite(v) for v in x):
            raise ValueError("observations must be finite")
        # init: quantile means, empirical variance-scaled vols
        xs = sorted(x)
        self.means = [xs[int((i + 0.5) * n / k)] for i in range(k)]
        m = sum(x) / n
        v = sum((val - m) ** 2 for val in x) / n or 1e-6
        base_sig = math.sqrt(max(v, 1e-8))
        self.vols = [base_sig * (0.7 + 0.3 * i / max(1, k - 1)) for i in range(k)]
        self.trans = [[(0.85 if i == j else 0.15 / max(1, k - 1)) for j in range(k)] for i in range(k)]

        for _ in range(iters):
            log_trans = [[math.log(max(self.trans[i][j], 1e-12)) for j in range(k)] for i in range(k)]
            loge = [[self._logN(val, self.means[s], self.vols[s]) for s in range(k)] for val in x]

            # Forward pass in log space
            alpha = [[loge[0][s] + math.log(1.0 / k) for s in range(k)]]
            for t in range(1, n):
                row = []
                for s in range(k):
                    prev_terms = [alpha[t - 1][p] + log_trans[p][s] for p in range(k)]
                    row.append(loge[t][s] + _logsumexp(prev_terms))
                alpha.append(row)

            # Backward pass in log space (no overflow regardless of series length/scale)
            beta = [[0.0] * k for _ in range(n)]
            for t in range(n - 2, -1, -1):
                for s in range(k):
                    terms = [log_trans[s][q] + loge[t + 1][q] + beta[t + 1][q] for q in range(k)]
                    beta[t][s] = _logsumexp(terms)

            # Posterior state occupation gamma[t][s] via log-sum-exp normalization
            gamma = []
            for t in range(n):
                log_ab = [alpha[t][s] + beta[t][s] for s in range(k)]
                norm_ab = _logsumexp(log_ab)
                gamma.append([math.exp(v_ab - norm_ab) for v_ab in log_ab])

            # Exact expected transition counts xi_t(i, j) in log space
            xi_num = [[0.0] * k for _ in range(k)]
            xi_den = [0.0] * k
            for t in range(n - 1):
                log_xi_t = [
                    [
                        alpha[t][i] + log_trans[i][j] + loge[t + 1][j] + beta[t + 1][j]
                        for j in range(k)
                    ]
                    for i in range(k)
                ]
                norm_xi = _logsumexp([val for row in log_xi_t for val in row])
                for i in range(k):
                    xi_den[i] += gamma[t][i]
                    for j in range(k):
                        xi_num[i][j] += math.exp(log_xi_t[i][j] - norm_xi)

            # M-step
            for s in range(k):
                w = sum(gamma[t][s] for t in range(n))
                if w < 1e-9:
                    continue
                self.means[s] = sum(gamma[t][s] * x[t] for t in range(n)) / w
                var = sum(gamma[t][s] * (x[t] - self.means[s]) ** 2 for t in range(n)) / w
                self.vols[s] = math.sqrt(max(var, 1e-10))

            for i in range(k):
                den = max(xi_den[i], 1e-12)
                row = [max(xi_num[i][j] / den, 1e-6) for j in range(k)]
                tot = sum(row) or 1.0
                self.trans[i] = [val / tot for val in row]
        return self

    @staticmethod
    def _logN(v: float, mu: float, sig: float) -> float:
        s = max(sig, 1e-8)
        return -0.5 * math.log(2 * math.pi * s * s) - (v - mu) ** 2 / (2 * s * s)

    def filter(self, x: list[float]) -> list[list[float]]:
        """Forward filtered state probabilities p(s_t | x_1..t)."""
        k = self.n_states
        probs: list[list[float]] = []
        prev = [1.0 / k] * k
        for v in x:
            log_like = [self._logN(v, self.means[s], self.vols[s]) for s in range(k)]
            pred = [sum(prev[p] * self.trans[p][s] for p in range(k)) for s in range(k)]
            log_un = [math.log(max(pred[s], 1e-300)) + log_like[s] for s in range(k)]
            norm = _logsumexp(log_un)
            post = [math.exp(lu - norm) for lu in log_un]
            probs.append(post)
            prev = post
        return probs

    def log_likelihood(self, x: list[float], initial_belief: list[float] | None = None) -> float:
        """Exact causal forward log-likelihood sum_t log p(x_t | x_1..t-1)."""
        k = self.n_states
        if not x:
            raise ValueError("observations cannot be empty")
        prev = list(initial_belief) if initial_belief is not None else [1.0 / k] * k
        total_ll = 0.0
        for v in x:
            pred = [sum(prev[p] * self.trans[p][s] for p in range(k)) for s in range(k)]
            log_terms = [math.log(max(pred[s], 1e-300)) + self._logN(v, self.means[s], self.vols[s]) for s in range(k)]
            step_ll = _logsumexp(log_terms)
            total_ll += step_ll
            prev = [math.exp(lt - step_ll) for lt in log_terms]
        return total_ll

    def predictive_distribution(self, belief: list[float], horizon: int) -> list[list[float]]:
        """Evolve belief h steps: full future regime distribution."""
        out = []
        b = list(belief)
        for _ in range(horizon):
            b = [sum(b[p] * self.trans[p][s] for p in range(len(b))) for s in range(len(b))]
            out.append(list(b))
        return out

    def stationary(self) -> list[float]:
        k = self.n_states
        # power iteration
        b = [1.0 / k] * k
        for _ in range(200):
            b = [sum(b[p] * self.trans[p][s] for p in range(k)) for s in range(k)]
        return b


@dataclass
class Kalman1D:
    """Scalar Kalman filter for latent level; exposes uncertainty (P)."""

    q: float = 1e-4
    r: float = 1e-2
    x: float = 0.0
    p: float = 1.0

    def step(self, z: float) -> tuple[float, float]:
        # predict
        pp = self.p + self.q
        # update
        k = pp / (pp + self.r)
        self.x = self.x + k * (z - self.x)
        self.p = (1 - k) * pp
        return self.x, self.p

    def run(self, series: list[float]) -> list[tuple[float, float]]:
        return [self.step(z) for z in series]


@dataclass(frozen=True, slots=True)
class RegimeConditionalAlpha:
    regime: int
    alpha_mean: float
    alpha_vol: float
    weight: float  # posterior weight of regime


def _pos(s: list[float]) -> list[float]:
    return [max(0.0, v) for v in s]


def regime_conditional_weights(
    pred_dist: list[float], regime_sharpes: list[float], risk_aversion: float = 1.0
) -> list[float]:
    """Posterior-weighted regime allocation (uncertainty-aware, sums to 1 if positive)."""
    scores = [max(s, 0.0) * p for s, p in zip(_pos(regime_sharpes), pred_dist)]
    tot = sum(scores)
    if tot <= 0:
        k = len(pred_dist)
        return [1.0 / k] * k
    return [s / tot for s in scores]
