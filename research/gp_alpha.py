"""Disciplined Formulaic Alpha Discovery via Genetic Programming (Research-Only).

Top-1% institutional design principles:
1. Research-only & fail-closed: never touches live execution or canonical indicators.
2. Strictly causal PIT inputs: bounded AST (depth <= 4), zero magic float constants,
   causal rolling operators only.
3. Purged & embargoed split: evolution sees ONLY inner purged training window;
   selection is frozen before touching the strict lockbox OOS slice.
4. Anti-redundancy & bloat control: fitness penalizes turnover, tree size, and max
   correlation to existing baseline factors.
5. Brutally honest multiple-testing accounting: every distinct expression evaluated
   across all generations counts toward `n_trials` in Bailey-Lopez de Prado DSR,
   combined with full CSCV/CPCV PBO, permutation p-value, TransactionCostEngine
   net Sharpe, SVD orthogonalization, and linear baseline ablation.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Sequence

import numpy as np
import pandas as pd

from delta_omega.alpha_risk import orthogonalize as svd_orthogonalize
from execution.cost_engine import TransactionCostEngine
from research.alpha_contract import AlphaContract, AlphaMetadata
from research.real_loop.features_fast import compute_features_fast
from research.real_loop.validate import ic_permutation_pvalue
from research.statistics.canonical import cpcv_pbo, deflated_sharpe, sharpe_ann

GP_ALPHA_VERSION = "gp-alpha-v1"

UNARY_OPS: tuple[str, ...] = (
    "neg",
    "abs",
    "tanh",
    "signed_sqrt",
    "ts_delta_5",
    "ts_mean_5",
    "ts_z_20",
    "cs_rank",
)

BINARY_OPS: tuple[str, ...] = (
    "add",
    "sub",
    "mul",
    "pdiv",
    "max2",
    "min2",
)


# ============================================================================
# EXPRESSION AST
# ============================================================================

@dataclass(frozen=True, slots=True)
class GPNode:
    """Immutable expression tree node with zero arbitrary float constants."""

    op: str  # "feat" | unary op | binary op
    left: GPNode | None = None
    right: GPNode | None = None
    feature: str | None = None

    def depth(self) -> int:
        if self.op == "feat":
            return 0
        ld = self.left.depth() if self.left is not None else 0
        rd = self.right.depth() if self.right is not None else 0
        return 1 + max(ld, rd)

    def size(self) -> int:
        if self.op == "feat":
            return 1
        ls = self.left.size() if self.left is not None else 0
        rs = self.right.size() if self.right is not None else 0
        return 1 + ls + rs

    def to_formula(self) -> str:
        if self.op == "feat":
            return str(self.feature)
        if self.op in UNARY_OPS:
            assert self.left is not None
            return f"{self.op}({self.left.to_formula()})"
        assert self.left is not None and self.right is not None
        if self.op in ("add", "mul", "max2", "min2"):
            a, b = self.left.to_formula(), self.right.to_formula()
            if a > b:
                a, b = b, a
            return f"{self.op}({a}, {b})"
        return f"{self.op}({self.left.to_formula()}, {self.right.to_formula()})"

    def used_features(self) -> tuple[str, ...]:
        out: set[str] = set()

        def _walk(node: GPNode) -> None:
            if node.op == "feat" and node.feature is not None:
                out.add(node.feature)
            if node.left is not None:
                _walk(node.left)
            if node.right is not None:
                _walk(node.right)

        _walk(self)
        return tuple(sorted(out))


# ============================================================================
# CAUSAL VECTORIZED OPERATORS ON (T, S) PANELS
# ============================================================================

def _ts_mean(arr: np.ndarray, window: int) -> np.ndarray:
    """Strictly causal trailing rolling mean along axis=0."""
    df = pd.DataFrame(arr)
    return df.rolling(window, min_periods=max(2, window // 2)).mean().to_numpy(dtype=np.float64)


def _ts_delta(arr: np.ndarray, lag: int) -> np.ndarray:
    out = np.full_like(arr, np.nan, dtype=np.float64)
    if arr.shape[0] > lag:
        out[lag:] = arr[lag:] - arr[:-lag]
    return out


def _ts_z(arr: np.ndarray, window: int) -> np.ndarray:
    """Strictly causal trailing z-score along axis=0."""
    df = pd.DataFrame(arr)
    minp = max(5, window // 2)
    mu = df.rolling(window, min_periods=minp).mean()
    sd = df.rolling(window, min_periods=minp).std(ddof=1).replace(0.0, np.nan)
    z = ((df - mu) / sd).to_numpy(dtype=np.float64)
    return np.clip(np.where(np.isfinite(z), z, 0.0), -5.0, 5.0)


def _cs_rank(arr: np.ndarray) -> np.ndarray:
    """Cross-sectional centered rank in [-0.5, 0.5] when S >= 2; causal trailing rank when S == 1."""
    t_len, n_sym = arr.shape
    if n_sym >= 2:
        df = pd.DataFrame(arr)
        r = df.rank(axis=1, pct=True) - 0.5
        out = r.to_numpy(dtype=np.float64)
        return np.where(np.isfinite(out), out, 0.0)
    # Single-asset fallback: strictly causal rolling 20-bar percentile rank
    s = pd.Series(arr[:, 0])
    r = s.rolling(20, min_periods=5).rank(pct=True) - 0.5
    out = r.to_numpy(dtype=np.float64).reshape(t_len, 1)
    return np.where(np.isfinite(out), out, 0.0)


def evaluate_ast(node: GPNode, features: dict[str, np.ndarray]) -> np.ndarray:
    """Evaluate a GPNode expression on aligned (T, S) causal feature arrays."""
    if node.op == "feat":
        assert node.feature is not None
        return features[node.feature]

    if node.op in UNARY_OPS:
        assert node.left is not None
        x = evaluate_ast(node.left, features)
        if node.op == "neg":
            out = -x
        elif node.op == "abs":
            out = np.abs(x)
        elif node.op == "tanh":
            out = np.tanh(x)
        elif node.op == "signed_sqrt":
            out = np.sign(x) * np.sqrt(np.abs(x))
        elif node.op == "ts_delta_5":
            out = _ts_delta(x, 5)
        elif node.op == "ts_mean_5":
            out = _ts_mean(x, 5)
        elif node.op == "ts_z_20":
            out = _ts_z(x, 20)
        elif node.op == "cs_rank":
            out = _cs_rank(x)
        else:
            raise ValueError(f"unknown unary op: {node.op}")
    else:
        assert node.left is not None and node.right is not None
        a = evaluate_ast(node.left, features)
        b = evaluate_ast(node.right, features)
        if node.op == "add":
            out = a + b
        elif node.op == "sub":
            out = a - b
        elif node.op == "mul":
            out = a * b
        elif node.op == "pdiv":
            denom = np.where(np.abs(b) > 1e-4, b, np.where(b >= 0, 1e-4, -1e-4))
            out = np.clip(a / denom, -10.0, 10.0)
        elif node.op == "max2":
            out = np.maximum(a, b)
        elif node.op == "min2":
            out = np.minimum(a, b)
        else:
            raise ValueError(f"unknown binary op: {node.op}")

    return np.where(np.isfinite(out), np.clip(out, -1e4, 1e4), 0.0)


# ============================================================================
# PANEL DATA CONTRACT
# ============================================================================

@dataclass(frozen=True, slots=True)
class AlphaPanel:
    """Aligned (T, S) panel of strictly causal features and forward return targets."""

    features: dict[str, np.ndarray]
    forward_returns: np.ndarray  # (T, S): close[t + horizon] / close[t] - 1
    symbols: tuple[str, ...]
    dates: pd.DatetimeIndex
    horizon: int = 5
    dataset_hash: str = ""
    warmup: int = 25

    def __post_init__(self) -> None:
        if not self.features:
            raise ValueError("AlphaPanel requires at least one feature.")
        shape = self.forward_returns.shape
        if len(shape) != 2 or shape[0] < 60 or shape[1] < 1:
            raise ValueError(f"invalid forward_returns shape {shape}; need T >= 60, S >= 1.")
        for name, arr in self.features.items():
            if arr.shape != shape:
                raise ValueError(f"feature {name} shape {arr.shape} != panel shape {shape}.")
        if len(self.symbols) != shape[1]:
            raise ValueError("symbols length mismatch.")

    @classmethod
    def from_bars(
        cls,
        bars: dict,
        horizon: int = 5,
        feature_cols: Sequence[str] | None = None,
        warmup: int = 25,
    ) -> "AlphaPanel":
        """Build an aligned PIT-safe AlphaPanel from {symbol: BarSet}."""
        if horizon < 1:
            raise ValueError("horizon must be >= 1.")
        syms = tuple(sorted(bars))
        if not syms:
            raise ValueError("bars must be non-empty.")

        common_idx = bars[syms[0]].frame.index
        for s in syms[1:]:
            common_idx = common_idx.intersection(bars[s].frame.index)
        common_idx = common_idx.sort_values()
        if len(common_idx) < 80:
            raise ValueError(f"insufficient aligned bars: {len(common_idx)} < 80.")

        per_sym_feat: dict[str, pd.DataFrame] = {}
        close_cols: list[np.ndarray] = []
        hash_parts: list[str] = []

        for s in syms:
            bs = bars[s]
            frame = bs.frame.reindex(common_idx)
            feat_df = compute_features_fast(frame, s, bs.data_hash)
            per_sym_feat[s] = feat_df
            px = frame["close"].to_numpy(dtype=np.float64)
            fwd = np.full(len(px), np.nan, dtype=np.float64)
            fwd[:-horizon] = px[horizon:] / np.clip(px[:-horizon], 1e-12, None) - 1.0
            close_cols.append(fwd)
            hash_parts.append(f"{s}:{bs.data_hash}")

        cols = tuple(feature_cols) if feature_cols is not None else tuple(per_sym_feat[syms[0]].columns)
        feat_arrays: dict[str, np.ndarray] = {}
        for c in cols:
            mat = np.column_stack([per_sym_feat[s][c].to_numpy(dtype=np.float64) for s in syms])
            feat_arrays[c] = np.where(np.isfinite(mat), mat, 0.0)

        fwd_mat = np.column_stack(close_cols)
        dhash = hashlib.sha256(",".join(hash_parts).encode()).hexdigest()[:16]
        return cls(
            features=feat_arrays,
            forward_returns=fwd_mat,
            symbols=syms,
            dates=common_idx,
            horizon=horizon,
            dataset_hash=dhash,
            warmup=warmup,
        )


# ============================================================================
# SIGNAL SCORING & PORTFOLIO RETURN PROXY
# ============================================================================

def _signals_to_weights(signal: np.ndarray) -> np.ndarray:
    """Convert raw (T, S) scores to market-neutral weights (S>=2) or bounded pos (S==1)."""
    n_sym = signal.shape[1]
    clean = np.where(np.isfinite(signal), signal, 0.0)
    if n_sym == 1:
        return np.tanh(clean)
    # Cross-sectional demean + L1 normalization (dollar-neutral, unit gross leverage)
    demeaned = clean - np.mean(clean, axis=1, keepdims=True)
    l1 = np.sum(np.abs(demeaned), axis=1, keepdims=True)
    return np.where(l1 > 1e-12, demeaned / np.maximum(l1, 1e-12), 0.0)


def _panel_rank_ic_series(signal: np.ndarray, fwd: np.ndarray) -> np.ndarray:
    """Per-timestamp rank IC (cross-sectional when S >= 4, else rolling time-series proxy)."""
    t_len, n_sym = signal.shape
    if n_sym >= 4:
        valid = np.isfinite(signal) & np.isfinite(fwd)
        s_clean = np.where(valid, signal, np.nan)
        f_clean = np.where(valid, fwd, np.nan)
        rx = pd.DataFrame(s_clean).rank(axis=1).to_numpy(dtype=np.float64)
        ry = pd.DataFrame(f_clean).rank(axis=1).to_numpy(dtype=np.float64)
        cnt = np.sum(valid, axis=1)
        rx_c = np.where(valid, rx - np.nanmean(rx, axis=1, keepdims=True), 0.0)
        ry_c = np.where(valid, ry - np.nanmean(ry, axis=1, keepdims=True), 0.0)
        num = np.sum(rx_c * ry_c, axis=1)
        den = np.sqrt(np.sum(rx_c * rx_c, axis=1) * np.sum(ry_c * ry_c, axis=1))
        ok = (cnt >= 4) & (den > 1e-12)
        return np.where(ok, num / np.where(ok, den, 1.0), 0.0)

    # S < 4: pool flattened finite pairs into rolling windows of 60 obs
    s_flat = signal.reshape(-1)
    f_flat = fwd.reshape(-1)
    mask = np.isfinite(s_flat) & np.isfinite(f_flat)
    s_ser = pd.Series(s_flat[mask])
    f_ser = pd.Series(f_flat[mask])
    if len(s_ser) < 20:
        return np.zeros(1, dtype=np.float64)
    w = min(60, max(15, len(s_ser) // 3))
    out = []
    for i in range(w, len(s_ser) + 1):
        c = s_ser.iloc[i - w : i].corr(f_ser.iloc[i - w : i], method="spearman")
        out.append(0.0 if c != c else float(c))
    return np.asarray(out, dtype=np.float64)


def _overall_rank_ic(signal: np.ndarray, fwd: np.ndarray) -> float:
    s_flat = signal.reshape(-1)
    f_flat = fwd.reshape(-1)
    mask = np.isfinite(s_flat) & np.isfinite(f_flat)
    if mask.sum() < 12:
        return 0.0
    sx = s_flat[mask]
    fy = f_flat[mask]
    if np.std(sx) < 1e-12 or np.std(fy) < 1e-12:
        return 0.0
    c = pd.Series(sx).corr(pd.Series(fy), method="spearman")
    return 0.0 if c != c else float(c)


def _nonoverlapping_returns(
    weights: np.ndarray,
    fwd: np.ndarray,
    horizon: int,
    cost_engine: TransactionCostEngine,
    spread_bps: float = 5.0,
    fee_bps: float = 1.0,
    slippage_bps: float = 2.0,
    participation_scale: float = 0.01,
) -> tuple[np.ndarray, np.ndarray, float, float]:
    """Compute non-overlapping holding-period gross & cost-adjusted returns.

    Returns (gross_rets, net_rets, mean_turnover, cost_bps_per_trade).
    """
    entries = np.arange(0, len(weights), horizon)
    if len(entries) < 3:
        z = np.zeros(max(1, len(entries)), dtype=np.float64)
        return z, z, 0.0, 0.0

    w_e = weights[entries]
    f_e = np.where(np.isfinite(fwd[entries]), fwd[entries], 0.0)
    gross = np.sum(w_e * f_e, axis=1)

    churn = np.zeros(len(entries), dtype=np.float64)
    churn[0] = float(np.sum(np.abs(w_e[0])))
    if len(entries) > 1:
        churn[1:] = np.sum(np.abs(w_e[1:] - w_e[:-1]), axis=1)

    mean_turn = float(np.mean(churn))
    sigma = float(np.std(f_e)) if f_e.size > 1 else 0.015
    participation = min(max(mean_turn * participation_scale, 0.0), 1.0)
    quote = cost_engine.quote_participation(
        participation,
        max(sigma, 1e-4),
        spread_bps=spread_bps,
        fee_bps=fee_bps,
        slippage_bps=slippage_bps,
    )
    net = gross - churn * (quote.total_bps / 1e4)
    return gross, net, mean_turn, float(quote.total_bps)


def _annualized_sharpe(rets: np.ndarray, horizon: int) -> float:
    r = rets[np.isfinite(rets)]
    if len(r) < 3:
        return 0.0
    sd = float(np.std(r, ddof=1))
    if sd <= 1e-12:
        return 0.0
    return float(np.mean(r) / sd * math.sqrt(252.0 / horizon))


# ============================================================================
# GP EVOLUTION ENGINE
# ============================================================================

@dataclass(frozen=True, slots=True)
class GPAlphaConfig:
    population_size: int = 40
    generations: int = 8
    max_depth: int = 3
    max_nodes: int = 12
    tournament_k: int = 4
    crossover_prob: float = 0.65
    mutation_prob: float = 0.25
    elitism: int = 4
    hall_of_fame_k: int = 8
    train_frac: float = 0.60
    embargo_bars: int = 5
    turnover_penalty: float = 0.35
    bloat_penalty: float = 0.03
    corr_penalty: float = 0.75
    min_oos_ic: float = 0.02
    min_dsr: float = 0.75
    max_pbo: float = 0.50
    max_pvalue: float = 0.05
    min_orth_ratio: float = 0.25
    spread_bps: float = 5.0
    fee_bps: float = 1.0
    slippage_bps: float = 2.0
    participation_scale: float = 0.01
    seed: int = 42


@dataclass(frozen=True, slots=True)
class EvaluatedIndividual:
    formula: str
    node: GPNode
    train_fitness: float
    train_ic: float
    train_icir: float
    train_turnover: float
    max_baseline_corr: float


@dataclass(frozen=True, slots=True)
class GPBenchmarkReport:
    version: str
    accepted: bool
    rejection_reasons: tuple[str, ...]
    best_formula: str
    used_features: tuple[str, ...]
    tree_depth: int
    tree_nodes: int
    total_trials_evaluated: int
    dataset_hash: str
    seed: int
    # In-sample (purged train) metrics
    is_ic: float
    is_icir: float
    is_net_sharpe: float
    # Out-of-sample (strict lockbox) metrics
    oos_ic: float
    oos_icir: float
    oos_ic_pvalue: float
    oos_gross_sharpe: float
    oos_net_sharpe: float
    oos_turnover: float
    cost_bps_per_trade: float
    cost_proxy: bool
    # Multiple-testing & overfitting gates
    dsr: float
    pbo: float | None
    pbo_method: str
    # Redundancy & baseline ablation
    orth_residual_ratio: float
    orth_residual_oos_ic: float
    baseline_oos_ic: float
    baseline_oos_net_sharpe: float
    beats_baseline: bool
    hall_of_fame: tuple[EvaluatedIndividual, ...] = ()


def _random_tree(
    rng: np.random.Generator,
    features: tuple[str, ...],
    max_depth: int,
    method: str,
    depth: int = 0,
) -> GPNode:
    if depth >= max_depth or (method == "grow" and depth > 0 and rng.random() < 0.35):
        feat = features[int(rng.integers(0, len(features)))]
        return GPNode(op="feat", feature=feat)
    if rng.random() < 0.45:
        op = UNARY_OPS[int(rng.integers(0, len(UNARY_OPS)))]
        child = _random_tree(rng, features, max_depth, method, depth + 1)
        return GPNode(op=op, left=child)
    op = BINARY_OPS[int(rng.integers(0, len(BINARY_OPS)))]
    left = _random_tree(rng, features, max_depth, method, depth + 1)
    right = _random_tree(rng, features, max_depth, method, depth + 1)
    return GPNode(op=op, left=left, right=right)


def _collect_nodes(node: GPNode) -> list[GPNode]:
    nodes = [node]
    if node.left is not None:
        nodes.extend(_collect_nodes(node.left))
    if node.right is not None:
        nodes.extend(_collect_nodes(node.right))
    return nodes


def _replace_subtree(root: GPNode, target_idx: int, replacement: GPNode) -> GPNode:
    counter = [0]

    def _walk(node: GPNode) -> GPNode:
        idx = counter[0]
        counter[0] += 1
        if idx == target_idx:
            return replacement
        if node.op == "feat":
            return node
        new_left = _walk(node.left) if node.left is not None else None
        new_right = _walk(node.right) if node.right is not None else None
        return GPNode(op=node.op, left=new_left, right=new_right, feature=node.feature)

    return _walk(root)


def _crossover(
    rng: np.random.Generator,
    p1: GPNode,
    p2: GPNode,
    max_depth: int,
    max_nodes: int,
) -> GPNode:
    n1 = _collect_nodes(p1)
    n2 = _collect_nodes(p2)
    idx1 = int(rng.integers(0, len(n1)))
    sub2 = n2[int(rng.integers(0, len(n2)))]
    child = _replace_subtree(p1, idx1, sub2)
    if child.depth() > max_depth or child.size() > max_nodes:
        return p1
    return child


def _mutate(
    rng: np.random.Generator,
    parent: GPNode,
    features: tuple[str, ...],
    max_depth: int,
    max_nodes: int,
) -> GPNode:
    nodes = _collect_nodes(parent)
    idx = int(rng.integers(0, len(nodes)))
    sub = _random_tree(rng, features, max(1, max_depth - 1), "grow")
    child = _replace_subtree(parent, idx, sub)
    if child.depth() > max_depth or child.size() > max_nodes:
        return parent
    return child


def _split_indices(panel: AlphaPanel, cfg: GPAlphaConfig) -> tuple[slice, slice]:
    """Purged train / strict lockbox OOS split (zero label overlap)."""
    t_len = panel.forward_returns.shape[0]
    oos_start = int(t_len * cfg.train_frac)
    train_end = oos_start - panel.horizon - cfg.embargo_bars
    if train_end - panel.warmup < 25:
        raise ValueError(
            f"insufficient purged training observations: train_end={train_end}, warmup={panel.warmup}."
        )
    oos_end = t_len - panel.horizon
    if oos_end - oos_start < 20:
        raise ValueError(
            f"insufficient OOS lockbox observations: oos_start={oos_start}, oos_end={oos_end}."
        )
    return slice(panel.warmup, train_end), slice(oos_start, oos_end)


def _baseline_signal(
    panel: AlphaPanel,
    train_sl: slice,
) -> np.ndarray:
    """Sign-aligned equal-weight linear blend of causal features (calibrated on train ONLY)."""
    fwd_tr = panel.forward_returns[train_sl]
    parts: list[np.ndarray] = []
    for arr in panel.features.values():
        ic_tr = _overall_rank_ic(arr[train_sl], fwd_tr)
        sign = 1.0 if ic_tr >= 0 else -1.0
        parts.append(sign * arr)
    return np.mean(np.stack(parts, axis=0), axis=0)


def _max_corr_to_baselines(
    sig_train: np.ndarray,
    baseline_vecs_train: list[np.ndarray],
) -> float:
    x = sig_train.reshape(-1)
    sx = float(np.std(x))
    if sx < 1e-12:
        return 1.0
    xc = x - np.mean(x)
    best = 0.0
    for b in baseline_vecs_train:
        den = sx * float(np.std(b)) * len(x)
        if den <= 1e-12:
            continue
        c = abs(float(np.dot(xc, b - np.mean(b))) / den)
        if c > best:
            best = c
    return best


def discover_and_audit_gp_alpha(
    panel: AlphaPanel,
    config: GPAlphaConfig | None = None,
    cost_engine: TransactionCostEngine | None = None,
) -> GPBenchmarkReport:
    """Run GP alpha search on purged train window and rigorously audit on lockbox OOS."""
    cfg = config or GPAlphaConfig()
    ce = cost_engine or TransactionCostEngine()
    rng = np.random.default_rng(cfg.seed)

    train_sl, oos_sl = _split_indices(panel, cfg)
    feat_names = tuple(sorted(panel.features))
    fwd_tr = panel.forward_returns[train_sl]
    fwd_oos = panel.forward_returns[oos_sl]

    # Precompute flattened train baseline vectors for anti-redundancy penalty
    baseline_vecs_train = [panel.features[f][train_sl].reshape(-1) for f in feat_names]

    eval_cache: dict[str, EvaluatedIndividual] = {}
    signal_cache: dict[str, np.ndarray] = {}

    def _evaluate(node: GPNode) -> EvaluatedIndividual:
        formula = node.to_formula()
        if formula in eval_cache:
            return eval_cache[formula]
        full_sig = evaluate_ast(node, panel.features)
        w_full = _signals_to_weights(full_sig)
        sig_tr = full_sig[train_sl]
        w_tr = w_full[train_sl]

        ic_tr = _overall_rank_ic(sig_tr, fwd_tr)
        ics_tr = _panel_rank_ic_series(sig_tr, fwd_tr)
        sd_ic = float(np.std(ics_tr, ddof=1)) if len(ics_tr) > 2 else 0.0
        icir_tr = float(np.mean(ics_tr) / sd_ic * math.sqrt(252.0)) if sd_ic > 1e-12 else 0.0

        # Turnover on train weights
        if len(w_tr) > 1:
            turn_tr = float(np.mean(np.sum(np.abs(w_tr[1:] - w_tr[:-1]), axis=1)))
        else:
            turn_tr = 0.0

        max_corr = _max_corr_to_baselines(sig_tr, baseline_vecs_train)

        # Penalize degenerate constant signals
        if float(np.std(sig_tr)) < 1e-9:
            fitness = -1e6
        else:
            fitness = (
                icir_tr
                - cfg.turnover_penalty * turn_tr
                - cfg.bloat_penalty * node.size()
                - cfg.corr_penalty * max_corr
            )

        ev = EvaluatedIndividual(
            formula=formula,
            node=node,
            train_fitness=float(fitness),
            train_ic=float(ic_tr),
            train_icir=float(icir_tr),
            train_turnover=float(turn_tr),
            max_baseline_corr=float(max_corr),
        )
        eval_cache[formula] = ev
        signal_cache[formula] = full_sig
        return ev

    # Ramped half-and-half initialization
    pop: list[GPNode] = []
    for i in range(cfg.population_size):
        d = 1 + (i % max(1, cfg.max_depth))
        method = "full" if i % 2 == 0 else "grow"
        node = _random_tree(rng, feat_names, min(d, cfg.max_depth), method)
        if node.size() <= cfg.max_nodes:
            pop.append(node)
        else:
            pop.append(GPNode(op="feat", feature=feat_names[i % len(feat_names)]))

    for _gen in range(cfg.generations):
        scored = [_evaluate(ind) for ind in pop]
        scored.sort(key=lambda e: e.train_fitness, reverse=True)

        next_pop: list[GPNode] = [e.node for e in scored[: cfg.elitism]]
        while len(next_pop) < cfg.population_size:
            def _pick() -> GPNode:
                idxs = rng.integers(0, len(scored), size=min(cfg.tournament_k, len(scored)))
                best_i = max(idxs, key=lambda idx: scored[int(idx)].train_fitness)
                return scored[int(best_i)].node

            p1 = _pick()
            r = float(rng.random())
            if r < cfg.crossover_prob:
                p2 = _pick()
                child = _crossover(rng, p1, p2, cfg.max_depth, cfg.max_nodes)
            elif r < cfg.crossover_prob + cfg.mutation_prob:
                child = _mutate(rng, p1, feat_names, cfg.max_depth, cfg.max_nodes)
            else:
                child = p1
            next_pop.append(child)
        pop = next_pop

    for ind in pop:
        _evaluate(ind)

    total_trials = len(eval_cache)
    ranked = sorted(eval_cache.values(), key=lambda e: e.train_fitness, reverse=True)
    hof = tuple(ranked[: cfg.hall_of_fame_k])
    best = ranked[0]

    # Full-signal evaluation (winner chosen PURELY by train_fitness!)
    best_sig = signal_cache[best.formula]
    best_w = _signals_to_weights(best_sig)

    # In-sample Sharpe
    _, is_net, _, _ = _nonoverlapping_returns(
        best_w[train_sl], fwd_tr, panel.horizon, ce,
        cfg.spread_bps, cfg.fee_bps, cfg.slippage_bps, cfg.participation_scale,
    )
    is_net_sharpe = _annualized_sharpe(is_net, panel.horizon)

    # Lockbox OOS metrics
    sig_oos = best_sig[oos_sl]
    w_oos = best_w[oos_sl]
    oos_ic = _overall_rank_ic(sig_oos, fwd_oos)
    oos_ics = _panel_rank_ic_series(sig_oos, fwd_oos)
    sd_oos_ic = float(np.std(oos_ics, ddof=1)) if len(oos_ics) > 2 else 0.0
    oos_icir = float(np.mean(oos_ics) / sd_oos_ic * math.sqrt(252.0)) if sd_oos_ic > 1e-12 else 0.0

    oos_gross, oos_net, oos_turn, cost_bps = _nonoverlapping_returns(
        w_oos, fwd_oos, panel.horizon, ce,
        cfg.spread_bps, cfg.fee_bps, cfg.slippage_bps, cfg.participation_scale,
    )
    oos_gross_sharpe = _annualized_sharpe(oos_gross, panel.horizon)
    oos_net_sharpe = _annualized_sharpe(oos_net, panel.horizon)

    # Permutation p-value on OOS flattened pairs (deterministic)
    s_oos_flat = pd.Series(sig_oos.reshape(-1))
    f_oos_flat = pd.Series(fwd_oos.reshape(-1))
    oos_pval = ic_permutation_pvalue(s_oos_flat, f_oos_flat, n_perm=399, seed=cfg.seed)

    # Honest DSR charging FULL total_trials across the entire GP search
    # (matches DELTA canonical convention: annualized Sharpe vs expected_max_sharpe(n_trials)).
    n_oos_obs = max(2, len(oos_net))
    net_series = pd.Series(oos_net)
    skew = float(net_series.skew()) if len(oos_net) > 3 else 0.0
    kurt = float(net_series.kurtosis() + 3.0) if len(oos_net) > 4 else 3.0
    skew = 0.0 if not math.isfinite(skew) else skew
    kurt = 3.0 if not math.isfinite(kurt) else max(1.0, kurt)
    dsr_val = float(deflated_sharpe(oos_net_sharpe, max(total_trials, 1), n_oos_obs, skew, kurt))

    # CPCV PBO over top hall-of-fame non-overlapping OOS+IS return panel
    pbo_val: float | None = None
    pbo_method = "unavailable"
    full_eval_sl = slice(panel.warmup, panel.forward_returns.shape[0] - panel.horizon)
    trial_cols: list[np.ndarray] = []
    for cand in ranked[: max(4, cfg.hall_of_fame_k)]:
        w_c = _signals_to_weights(signal_cache[cand.formula])[full_eval_sl]
        _, net_c, _, _ = _nonoverlapping_returns(
            w_c, panel.forward_returns[full_eval_sl], panel.horizon, ce,
            cfg.spread_bps, cfg.fee_bps, cfg.slippage_bps, cfg.participation_scale,
        )
        if np.std(net_c) > 1e-12:
            trial_cols.append(net_c)

    if len(trial_cols) >= 2 and len(trial_cols[0]) >= 12:
        ret_panel = np.column_stack(trial_cols)
        n_parts = 6 if ret_panel.shape[0] >= 18 else 4
        try:
            cpcv_out = cpcv_pbo(ret_panel, n_partitions=n_parts, n_test=2, embargo_pct=0.02)
            pbo_val = float(cpcv_out["pbo"])
            pbo_method = str(cpcv_out["method"])
        except Exception:
            pbo_val = None

    # SVD Orthogonalization against existing baseline features on OOS
    q_mat = np.column_stack([panel.features[f][oos_sl].reshape(-1) for f in feat_names])
    a_vec = sig_oos.reshape(-1)
    orth_ratio = 0.0
    orth_res_ic = 0.0
    orth_pass = False
    try:
        orth_vec = svd_orthogonalize(a_vec, q_mat, min_ratio=cfg.min_orth_ratio)
        # Recompute actual residual ratio before normalization
        u, s, _ = np.linalg.svd(q_mat, full_matrices=False)
        rank = int((s > max(q_mat.shape) * np.finfo(float).eps * (s[0] if s.size else 1.0)).sum())
        q_basis = u[:, :rank]
        proj = a_vec - q_basis @ (q_basis.T @ a_vec)
        nrm = float(np.linalg.norm(a_vec))
        orth_ratio = float(np.linalg.norm(proj)) / nrm if nrm > 1e-12 else 0.0
        orth_res_ic = _overall_rank_ic(orth_vec.reshape(sig_oos.shape), fwd_oos)
        orth_pass = orth_ratio >= cfg.min_orth_ratio and orth_res_ic > 0.0
    except ValueError:
        orth_ratio = 0.0
        orth_res_ic = 0.0
        orth_pass = False

    # Linear baseline ablation on exact same split
    base_sig = _baseline_signal(panel, train_sl)
    base_w = _signals_to_weights(base_sig)
    base_oos_ic = _overall_rank_ic(base_sig[oos_sl], fwd_oos)
    _, base_oos_net, _, _ = _nonoverlapping_returns(
        base_w[oos_sl], fwd_oos, panel.horizon, ce,
        cfg.spread_bps, cfg.fee_bps, cfg.slippage_bps, cfg.participation_scale,
    )
    base_oos_net_sharpe = _annualized_sharpe(base_oos_net, panel.horizon)
    beats_baseline = oos_net_sharpe > base_oos_net_sharpe

    # Fail-closed institutional acceptance gate
    reasons: list[str] = []
    if oos_ic < cfg.min_oos_ic:
        reasons.append(f"oos_ic {oos_ic:.4f} < {cfg.min_oos_ic:.4f}")
    if best.train_ic == 0 or (oos_ic > 0) != (best.train_ic > 0):
        reasons.append("oos_ic sign flipped or zero vs train_ic")
    if oos_net_sharpe <= 0:
        reasons.append(f"oos_net_sharpe {oos_net_sharpe:.3f} <= 0")
    if dsr_val < cfg.min_dsr:
        reasons.append(f"dsr {dsr_val:.4f} < {cfg.min_dsr:.2f} (n_trials={total_trials})")
    if pbo_val is None:
        reasons.append("cpcv_pbo unavailable")
    elif pbo_val > cfg.max_pbo:
        reasons.append(f"cpcv_pbo {pbo_val:.3f} > {cfg.max_pbo:.2f}")
    if oos_pval >= cfg.max_pvalue:
        reasons.append(f"oos_ic_pvalue {oos_pval:.4f} >= {cfg.max_pvalue:.2f}")
    if not orth_pass:
        reasons.append(
            f"redundant_or_negative_residual (ratio={orth_ratio:.3f}, res_ic={orth_res_ic:.4f})"
        )
    if not beats_baseline:
        reasons.append(
            f"does_not_beat_linear_baseline (gp={oos_net_sharpe:.3f} <= base={base_oos_net_sharpe:.3f})"
        )

    return GPBenchmarkReport(
        version=GP_ALPHA_VERSION,
        accepted=len(reasons) == 0,
        rejection_reasons=tuple(reasons),
        best_formula=best.formula,
        used_features=best.node.used_features(),
        tree_depth=best.node.depth(),
        tree_nodes=best.node.size(),
        total_trials_evaluated=total_trials,
        dataset_hash=panel.dataset_hash,
        seed=cfg.seed,
        is_ic=best.train_ic,
        is_icir=best.train_icir,
        is_net_sharpe=is_net_sharpe,
        oos_ic=oos_ic,
        oos_icir=oos_icir,
        oos_ic_pvalue=float(oos_pval),
        oos_gross_sharpe=oos_gross_sharpe,
        oos_net_sharpe=oos_net_sharpe,
        oos_turnover=oos_turn,
        cost_bps_per_trade=cost_bps,
        cost_proxy=ce.is_proxy,
        dsr=dsr_val,
        pbo=pbo_val,
        pbo_method=pbo_method,
        orth_residual_ratio=orth_ratio,
        orth_residual_oos_ic=orth_res_ic,
        baseline_oos_ic=base_oos_ic,
        baseline_oos_net_sharpe=base_oos_net_sharpe,
        beats_baseline=beats_baseline,
        hall_of_fame=hof,
    )


def to_alpha_contract(
    report: GPBenchmarkReport,
    alpha_id: str,
    universe: tuple[str, ...],
    frequency: str = "1d",
) -> AlphaContract:
    """Wrap GPBenchmarkReport into DELTA's canonical AlphaContract (research-only)."""
    meta = AlphaMetadata(
        factor_id=alpha_id,
        formula=report.best_formula,
        hypothesis=(
            f"GP-discovered symbolic factor over {','.join(report.used_features)} "
            f"(audited with {report.total_trials_evaluated} trials, CPCV PBO, SVD orthogonalization)"
        ),
        data_dependencies=report.used_features,
        pit_requirement="shift(1) causal features + purged/embargoed OOS lockbox",
        universe=",".join(universe),
        frequency=frequency,
        turnover=report.oos_turnover,
        neutralization=("cross_sectional_mean",),
        ic_is=report.is_ic,
        icir=report.oos_icir,
        ic_oos=report.oos_ic,
        cost_adjusted_sharpe=report.oos_net_sharpe,
        n_trials=report.total_trials_evaluated,
        failure_modes=report.rejection_reasons,
    )
    return AlphaContract(
        alpha_id=alpha_id,
        metadata=meta,
        dataset_hash=report.dataset_hash,
        seed=report.seed,
    )


def run_gp_discovery(
    symbols: Sequence[str],
    days: int = 365,
    horizon: int = 5,
    config: GPAlphaConfig | None = None,
    cost_engine: TransactionCostEngine | None = None,
    allow_synthetic: bool | None = None,
) -> dict:
    """High-level research runner over DELTA market_data (fail-closed in DATA_MODE=LIVE)."""
    from research.real_loop.market_data import fetch_bars

    syms = sorted({s.strip().upper() for s in symbols if s.strip()})
    if not syms:
        raise ValueError("symbols must be non-empty.")
    bars = fetch_bars(syms, days=int(days), allow_synthetic=allow_synthetic)
    sources = sorted({b.source for b in bars.values()})
    panel = AlphaPanel.from_bars(bars, horizon=int(horizon))
    report = discover_and_audit_gp_alpha(panel, config=config, cost_engine=cost_engine)
    return {
        "version": report.version,
        "symbols": list(panel.symbols),
        "data_sources": sources,
        "simulation": any(src != "yahoo" for src in sources),
        "accepted": report.accepted,
        "rejection_reasons": list(report.rejection_reasons),
        "best_formula": report.best_formula,
        "used_features": list(report.used_features),
        "total_trials_evaluated": report.total_trials_evaluated,
        "is_ic": round(report.is_ic, 4),
        "oos_ic": round(report.oos_ic, 4),
        "oos_ic_pvalue": round(report.oos_ic_pvalue, 4),
        "oos_net_sharpe": round(report.oos_net_sharpe, 4),
        "baseline_oos_net_sharpe": round(report.baseline_oos_net_sharpe, 4),
        "beats_baseline": report.beats_baseline,
        "dsr": round(report.dsr, 4),
        "pbo": None if report.pbo is None else round(report.pbo, 4),
        "orth_residual_ratio": round(report.orth_residual_ratio, 4),
        "orth_residual_oos_ic": round(report.orth_residual_oos_ic, 4),
        "dataset_hash": report.dataset_hash,
    }


__all__ = [
    "GP_ALPHA_VERSION",
    "GPNode",
    "GPAlphaConfig",
    "AlphaPanel",
    "EvaluatedIndividual",
    "GPBenchmarkReport",
    "evaluate_ast",
    "discover_and_audit_gp_alpha",
    "to_alpha_contract",
    "run_gp_discovery",
]


if __name__ == "__main__":
    import argparse
    import json as _json

    parser = argparse.ArgumentParser(description="DELTA GP Alpha Discovery (research-only)")
    parser.add_argument("--symbols", nargs="+", default=["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META"])
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--horizon", type=int, default=5)
    parser.add_argument("--generations", type=int, default=8)
    parser.add_argument("--population", type=int, default=40)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    cfg = GPAlphaConfig(
        population_size=args.population,
        generations=args.generations,
        seed=args.seed,
    )
    print(_json.dumps(run_gp_discovery(args.symbols, days=args.days, horizon=args.horizon, config=cfg), indent=2))

