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
            min_var = max(1e-10, 0.01 * base_sig * base_sig)
            for s in range(k):
                w = sum(gamma[t][s] for t in range(n))
                if w < 1e-9:
                    continue
                self.means[s] = sum(gamma[t][s] * x[t] for t in range(n)) / w
                var = sum(gamma[t][s] * (x[t] - self.means[s]) ** 2 for t in range(n)) / w
                self.vols[s] = math.sqrt(max(var, min_var))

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
        # power iteration with renormalization to prevent floating-point drift
        b = [1.0 / k] * k
        for _ in range(200):
            b = [sum(b[p] * self.trans[p][s] for p in range(k)) for s in range(k)]
            tot = sum(b) or 1.0
            b = [v / tot for v in b]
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
    inv_ra = 1.0 / max(risk_aversion, 1e-3)
    scores = [(max(s, 0.0) ** inv_ra) * p for s, p in zip(_pos(regime_sharpes), pred_dist)]
    tot = sum(scores)
    if tot <= 0:
        k = len(pred_dist)
        return [1.0 / k] * k
    return [s / tot for s in scores]


@dataclass
class StudentTHMM:
    """Heavy-tailed Student-t Hidden Markov Model (EM / Baum-Welch in log-space).

    Models financial return fat tails (kurtosis > 3) so single extreme shocks
    do not trigger spurious regime switches.
    """

    n_states: int = 3
    df: float = 5.0
    seed: int = 7
    trans: list[list[float]] = field(default_factory=list)
    means: list[float] = field(default_factory=list)
    scales: list[float] = field(default_factory=list)

    @staticmethod
    def _log_student_t(v: float, mu: float, scale: float, df: float) -> float:
        s = max(scale, 1e-8)
        nu = max(df, 2.5)
        z = (v - mu) / s
        c = (
            math.lgamma(0.5 * (nu + 1.0))
            - math.lgamma(0.5 * nu)
            - 0.5 * math.log(nu * math.pi)
            - math.log(s)
        )
        return c - 0.5 * (nu + 1.0) * math.log1p((z * z) / nu)

    def fit(self, x: list[float], iters: int = 20) -> "StudentTHMM":
        k = self.n_states
        n = len(x)
        if n < k + 2:
            raise ValueError("not enough observations for StudentTHMM")
        if any(not math.isfinite(v) for v in x):
            raise ValueError("observations must be finite")
        nu = max(self.df, 2.5)
        xs = sorted(x)
        self.means = [xs[int((i + 0.5) * n / k)] for i in range(k)]
        m = sum(x) / n
        v = sum((val - m) ** 2 for val in x) / n or 1e-6
        base_sig = math.sqrt(max(v, 1e-8)) * math.sqrt((nu - 2.0) / nu)
        self.scales = [base_sig * (0.7 + 0.3 * i / max(1, k - 1)) for i in range(k)]
        self.trans = [[(0.88 if i == j else 0.12 / max(1, k - 1)) for j in range(k)] for i in range(k)]
        min_var = max(1e-10, 0.01 * base_sig * base_sig)

        for _ in range(iters):
            log_trans = [[math.log(max(self.trans[i][j], 1e-12)) for j in range(k)] for i in range(k)]
            loge = [[self._log_student_t(val, self.means[s], self.scales[s], nu) for s in range(k)] for val in x]

            alpha = [[loge[0][s] + math.log(1.0 / k) for s in range(k)]]
            for t in range(1, n):
                row = []
                for s in range(k):
                    prev_terms = [alpha[t - 1][p] + log_trans[p][s] for p in range(k)]
                    row.append(loge[t][s] + _logsumexp(prev_terms))
                alpha.append(row)

            beta = [[0.0] * k for _ in range(n)]
            for t in range(n - 2, -1, -1):
                for s in range(k):
                    terms = [log_trans[s][q] + loge[t + 1][q] + beta[t + 1][q] for q in range(k)]
                    beta[t][s] = _logsumexp(terms)

            gamma = []
            for t in range(n):
                log_ab = [alpha[t][s] + beta[t][s] for s in range(k)]
                norm_ab = _logsumexp(log_ab)
                gamma.append([math.exp(v_ab - norm_ab) for v_ab in log_ab])

            xi_num = [[0.0] * k for _ in range(k)]
            xi_den = [0.0] * k
            for t in range(n - 1):
                log_xi_t = [
                    [alpha[t][i] + log_trans[i][j] + loge[t + 1][j] + beta[t + 1][j] for j in range(k)]
                    for i in range(k)
                ]
                norm_xi = _logsumexp([val for row in log_xi_t for val in row])
                for i in range(k):
                    xi_den[i] += gamma[t][i]
                    for j in range(k):
                        xi_num[i][j] += math.exp(log_xi_t[i][j] - norm_xi)

            # Student-t EM M-step with Gamma precision weights u_{t,s}
            for s in range(k):
                sig_s = max(self.scales[s], 1e-8)
                mu_s = self.means[s]
                u = [
                    (nu + 1.0) / (nu + ((x[t] - mu_s) / sig_s) ** 2)
                    for t in range(n)
                ]
                wu_sum = sum(gamma[t][s] * u[t] for t in range(n))
                w_sum = sum(gamma[t][s] for t in range(n))
                if wu_sum < 1e-9 or w_sum < 1e-9:
                    continue
                new_mu = sum(gamma[t][s] * u[t] * x[t] for t in range(n)) / wu_sum
                new_var = sum(gamma[t][s] * u[t] * (x[t] - new_mu) ** 2 for t in range(n)) / w_sum
                self.means[s] = new_mu
                self.scales[s] = math.sqrt(max(new_var, min_var))

            for i in range(k):
                den = max(xi_den[i], 1e-12)
                row = [max(xi_num[i][j] / den, 1e-6) for j in range(k)]
                tot = sum(row) or 1.0
                self.trans[i] = [val / tot for val in row]
        return self

    def filter(self, x: list[float]) -> list[list[float]]:
        k = self.n_states
        nu = max(self.df, 2.5)
        probs: list[list[float]] = []
        prev = [1.0 / k] * k
        for v in x:
            log_like = [self._log_student_t(v, self.means[s], self.scales[s], nu) for s in range(k)]
            pred = [sum(prev[p] * self.trans[p][s] for p in range(k)) for s in range(k)]
            log_un = [math.log(max(pred[s], 1e-300)) + log_like[s] for s in range(k)]
            norm = _logsumexp(log_un)
            post = [math.exp(lu - norm) for lu in log_un]
            probs.append(post)
            prev = post
        return probs

    def log_likelihood(self, x: list[float], initial_belief: list[float] | None = None) -> float:
        k = self.n_states
        nu = max(self.df, 2.5)
        if not x:
            raise ValueError("observations cannot be empty")
        prev = list(initial_belief) if initial_belief is not None else [1.0 / k] * k
        total_ll = 0.0
        for v in x:
            pred = [sum(prev[p] * self.trans[p][s] for p in range(k)) for s in range(k)]
            log_terms = [
                math.log(max(pred[s], 1e-300)) + self._log_student_t(v, self.means[s], self.scales[s], nu)
                for s in range(k)
            ]
            step_ll = _logsumexp(log_terms)
            total_ll += step_ll
            prev = [math.exp(lt - step_ll) for lt in log_terms]
        return total_ll

    def stationary(self) -> list[float]:
        k = self.n_states
        b = [1.0 / k] * k
        for _ in range(200):
            b = [sum(b[p] * self.trans[p][s] for p in range(k)) for s in range(k)]
            tot = sum(b) or 1.0
            b = [v / tot for v in b]
        return b


@dataclass
class StatisticalJumpModel:
    """Nystrup-Kolm-Lindström Statistical Jump Model (SJM).

    Minimizes sum_t ||z_t - mu_{s_t}||^2 + jump_penalty * sum_{t>0} 1[s_t != s_{t-1}]
    over causal standardized multi-horizon return/volatility features via exact
    Viterbi dynamic programming + coordinate descent.
    """

    n_states: int = 3
    jump_penalty: float = 25.0
    vol_window: int = 10
    centroids: list[list[float]] = field(default_factory=list)
    feat_means: list[float] = field(default_factory=list)
    feat_stds: list[float] = field(default_factory=list)
    trans: list[list[float]] = field(default_factory=list)

    def _extract_raw_features(self, x: list[float]) -> list[list[float]]:
        w = max(2, self.vol_window)
        feats: list[list[float]] = []
        ema_fast = x[0]
        ema_slow = x[0]
        for t, r in enumerate(x):
            lo = max(0, t - w + 1)
            win = x[lo:t + 1]
            m = sum(win) / len(win)
            vol = math.sqrt(sum((v - m) ** 2 for v in win) / len(win) + 1e-10)
            down = math.sqrt(sum(min(v, 0.0) ** 2 for v in win) / len(win) + 1e-10)
            ema_fast = 0.25 * r + 0.75 * ema_fast
            ema_slow = 0.08 * r + 0.92 * ema_slow
            feats.append([r, vol, down, ema_fast - ema_slow])
        return feats

    def _standardize(self, raw: list[list[float]], *, fit_scaler: bool) -> list[list[float]]:
        d = len(raw[0])
        n = len(raw)
        if fit_scaler:
            self.feat_means = [sum(row[j] for row in raw) / n for j in range(d)]
            self.feat_stds = [
                max(math.sqrt(sum((row[j] - self.feat_means[j]) ** 2 for row in raw) / n), 1e-8)
                for j in range(d)
            ]
        return [
            [(row[j] - self.feat_means[j]) / self.feat_stds[j] for j in range(d)]
            for row in raw
        ]

    @staticmethod
    def _sq_dist(a: list[float], b: list[float]) -> float:
        return sum((x - y) * (x - y) for x, y in zip(a, b))

    def _viterbi(self, z: list[list[float]]) -> list[int]:
        n = len(z)
        k = self.n_states
        lam = max(0.0, self.jump_penalty)
        dp = [[0.0] * k for _ in range(n)]
        back = [[0] * k for _ in range(n)]
        for s in range(k):
            dp[0][s] = self._sq_dist(z[0], self.centroids[s])
        for t in range(1, n):
            for s in range(k):
                emit = self._sq_dist(z[t], self.centroids[s])
                best_cost = float("inf")
                best_prev = 0
                for p in range(k):
                    cost = dp[t - 1][p] + (0.0 if p == s else lam) + emit
                    if cost < best_cost:
                        best_cost = cost
                        best_prev = p
                dp[t][s] = best_cost
                back[t][s] = best_prev
        states = [0] * n
        states[-1] = min(range(k), key=lambda s: dp[-1][s])
        for t in range(n - 2, -1, -1):
            states[t] = back[t + 1][states[t + 1]]
        return states

    def fit(self, x: list[float], iters: int = 15) -> "StatisticalJumpModel":
        k = self.n_states
        n = len(x)
        if n < k + 2:
            raise ValueError("not enough observations for StatisticalJumpModel")
        if any(not math.isfinite(v) for v in x):
            raise ValueError("observations must be finite")
        raw = self._extract_raw_features(x)
        z = self._standardize(raw, fit_scaler=True)
        d = len(z[0])

        # Deterministic quantile initialization sorted by volatility feature (col 1)
        order = sorted(range(n), key=lambda i: z[i][1])
        self.centroids = [list(z[order[int((s + 0.5) * n / k)]]) for s in range(k)]

        prev_states: list[int] = []
        states = [0] * n
        for _ in range(iters):
            states = self._viterbi(z)
            if states == prev_states:
                break
            prev_states = states
            for s in range(k):
                members = [z[t] for t in range(n) if states[t] == s]
                if members:
                    m_len = len(members)
                    self.centroids[s] = [sum(row[j] for row in members) / m_len for j in range(d)]

        # Estimate empirical transition matrix with Laplace smoothing
        counts = [[1e-3] * k for _ in range(k)]
        for t in range(n - 1):
            counts[states[t]][states[t + 1]] += 1.0
        self.trans = []
        for i in range(k):
            tot = sum(counts[i]) or 1.0
            self.trans.append([c / tot for c in counts[i]])
        return self

    def predict_online(self, x: list[float]) -> list[int]:
        """Causal online Viterbi-filtered regime labels (no future lookahead)."""
        if not self.centroids:
            raise ValueError("StatisticalJumpModel must be fitted before predict_online")
        raw = self._extract_raw_features(x)
        z = self._standardize(raw, fit_scaler=False)
        k = self.n_states
        lam = max(0.0, self.jump_penalty)
        dp = [self._sq_dist(z[0], self.centroids[s]) for s in range(k)]
        labels = [min(range(k), key=lambda s: dp[s])]
        for t in range(1, len(z)):
            new_dp = [0.0] * k
            for s in range(k):
                emit = self._sq_dist(z[t], self.centroids[s])
                new_dp[s] = min(dp[p] + (0.0 if p == s else lam) for p in range(k)) + emit
            dp = new_dp
            labels.append(min(range(k), key=lambda s: dp[s]))
        return labels


@dataclass
class MertonJumpDiffusion:
    """Merton (1976) Jump-Diffusion model estimated via truncated Poisson-Gaussian EM.

    r_t = drift + sigma * Z_t + sum_{i=1}^{N_t} Y_i,  N_t ~ Poisson(lam), Y_i ~ N(mu_j, sig_j^2).
    """

    max_jumps: int = 6
    drift: float = 0.0
    sigma: float = 0.01
    jump_intensity: float = 0.05
    jump_mean: float = 0.0
    jump_vol: float = 0.02

    @staticmethod
    def _log_poisson(k: int, lam: float) -> float:
        l_pos = max(lam, 1e-12)
        return k * math.log(l_pos) - l_pos - math.lgamma(k + 1)

    @staticmethod
    def _log_norm(v: float, mu: float, var: float) -> float:
        v_pos = max(var, 1e-12)
        return -0.5 * math.log(2.0 * math.pi * v_pos) - 0.5 * ((v - mu) ** 2) / v_pos

    def fit(self, x: list[float], iters: int = 25) -> "MertonJumpDiffusion":
        n = len(x)
        if n < 10:
            raise ValueError("not enough observations for MertonJumpDiffusion")
        if any(not math.isfinite(v) for v in x):
            raise ValueError("observations must be finite")
        m = sum(x) / n
        var = sum((v - m) ** 2 for v in x) / n or 1e-6
        self.drift = m
        self.sigma = math.sqrt(max(0.7 * var, 1e-10))
        self.jump_intensity = 0.05
        self.jump_mean = 0.0
        self.jump_vol = math.sqrt(max(2.0 * var, 1e-8))
        k_max = max(2, self.max_jumps)
        min_var = max(1e-10, 0.01 * var)

        for _ in range(iters):
            sig2 = max(self.sigma * self.sigma, min_var)
            jv2 = max(self.jump_vol * self.jump_vol, min_var)
            resp: list[list[float]] = []
            for r in x:
                log_p = [
                    self._log_poisson(j, self.jump_intensity)
                    + self._log_norm(r, self.drift + j * self.jump_mean, sig2 + j * jv2)
                    for j in range(k_max + 1)
                ]
                norm = _logsumexp(log_p)
                resp.append([math.exp(lp - norm) for lp in log_p])

            # M-step
            expected_jumps = sum(sum(j * resp[t][j] for j in range(k_max + 1)) for t in range(n))
            self.jump_intensity = max(1e-4, min(0.95, expected_jumps / n))

            # Update jump_mean & jump_vol from jump-conditioned observations (j >= 1)
            w_jump = sum(sum(j * resp[t][j] for j in range(1, k_max + 1)) for t in range(n))
            if w_jump > 1e-6:
                jm_num = sum(
                    sum(resp[t][j] * (x[t] - self.drift) for j in range(1, k_max + 1))
                    for t in range(n)
                )
                self.jump_mean = jm_num / w_jump
                jv_num = sum(
                    sum(
                        resp[t][j] * max(0.0, ((x[t] - self.drift - j * self.jump_mean) ** 2 - sig2) / j)
                        for j in range(1, k_max + 1)
                    )
                    for t in range(n)
                )
                self.jump_vol = math.sqrt(max(jv_num / max(sum(sum(resp[t][j] for j in range(1, k_max + 1)) for t in range(n)), 1e-6), min_var))

            # Update diffusive drift & sigma from zero-jump responsibility (j == 0)
            w0 = sum(resp[t][0] for t in range(n))
            if w0 > 1e-6:
                self.drift = sum(resp[t][0] * x[t] for t in range(n)) / w0
                d_var = sum(resp[t][0] * (x[t] - self.drift) ** 2 for t in range(n)) / w0
                self.sigma = math.sqrt(max(d_var, min_var))
        return self

    def log_likelihood(self, x: list[float]) -> float:
        if not x:
            raise ValueError("observations cannot be empty")
        sig2 = max(self.sigma * self.sigma, 1e-12)
        jv2 = max(self.jump_vol * self.jump_vol, 1e-12)
        k_max = max(2, self.max_jumps)
        total = 0.0
        for r in x:
            terms = [
                self._log_poisson(j, self.jump_intensity)
                + self._log_norm(r, self.drift + j * self.jump_mean, sig2 + j * jv2)
                for j in range(k_max + 1)
            ]
            total += _logsumexp(terms)
        return total

    def jump_probability(self, r: float) -> float:
        """Posterior probability P(N_t >= 1 | r_t) that observation r is a jump."""
        sig2 = max(self.sigma * self.sigma, 1e-12)
        jv2 = max(self.jump_vol * self.jump_vol, 1e-12)
        k_max = max(2, self.max_jumps)
        terms = [
            self._log_poisson(j, self.jump_intensity)
            + self._log_norm(r, self.drift + j * self.jump_mean, sig2 + j * jv2)
            for j in range(k_max + 1)
        ]
        norm = _logsumexp(terms)
        p0 = math.exp(terms[0] - norm)
        return max(0.0, min(1.0, 1.0 - p0))
