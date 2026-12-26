"""Specialized Neural Architectures (DELTA-LOB & Advanced Forecasting):
  - DeepLOBForecaster (Zhang, Zohren, Roberts 2019): spatial-temporal Conv2d + Inception + LSTM for L2 limit-order books
  - NHiTSForecaster: multi-rate hierarchical interpolation stacks for 1D/multi-horizon series
  - QuantileNeuralForecaster: monotone [q05, q50, q95] pinball-loss uncertainty forecaster

Strictly research-only (`execution_eligible = False`).
"""
from __future__ import annotations

import copy
import math
from typing import Sequence

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

from quant.forecasting.deep import _SequenceForecaster, _causal_seq_features, _window_local_vol


class _DeepLOBModule(nn.Module):
    """Spatial-temporal CNN + Inception + LSTM over L2 limit order book (B, 1, T, 4*levels)."""

    def __init__(self, levels: int = 5, n_classes: int = 3, hidden: int = 32) -> None:
        super().__init__()
        width = 4 * levels
        self.conv1 = nn.Sequential(
            nn.Conv2d(1, 16, kernel_size=(1, 2), stride=(1, 2)),
            nn.LeakyReLU(0.01),
            nn.Conv2d(16, 16, kernel_size=(4, 1), padding=(3, 0)),
            nn.LeakyReLU(0.01),
        )
        # Compress pairs of ask/bid levels -> volume/price interaction
        k_lvl = max(1, width // 2)
        self.conv2 = nn.Sequential(
            nn.Conv2d(16, 32, kernel_size=(1, k_lvl)),
            nn.LeakyReLU(0.01),
        )
        self.inc1 = nn.Conv1d(32, 16, kernel_size=1)
        self.inc3 = nn.Conv1d(32, 16, kernel_size=3, padding=2)
        self.inc5 = nn.Conv1d(32, 16, kernel_size=5, padding=4)
        self.lstm = nn.LSTM(input_size=48, hidden_size=hidden, batch_first=True)
        self.head = nn.Linear(hidden, n_classes)

    def forward(self, x_lob: torch.Tensor) -> torch.Tensor:
        # x_lob: (B, T, 4*levels)
        t_len = x_lob.shape[1]
        h = x_lob.unsqueeze(1)  # (B, 1, T, 4*levels)
        h = self.conv1(h)[:, :, :t_len, :]
        h = self.conv2(h).squeeze(-1)  # (B, 32, T)
        i1 = F.gelu(self.inc1(h))
        i3 = F.gelu(self.inc3(h)[:, :, :t_len])
        i5 = F.gelu(self.inc5(h)[:, :, :t_len])
        seq = torch.cat([i1, i3, i5], dim=1).transpose(1, 2)  # (B, T, 48)
        out, _ = self.lstm(seq)
        return self.head(out[:, -1, :])


class DeepLOBForecaster:
    """Order-book mid-price direction classifier (down=0, stationary=1, up=2) on L2 snapshots."""

    name = "deeplob"

    def __init__(self, levels: int = 5, lookback: int = 20, epochs: int = 8, lr: float = 1e-3, seed: int = 7) -> None:
        self.levels = int(levels)
        self.lookback = int(lookback)
        self.epochs = int(epochs)
        self.lr = float(lr)
        self.seed = int(seed)
        self.module = _DeepLOBModule(levels=self.levels)
        self.mean_: np.ndarray | None = None
        self.std_: np.ndarray | None = None
        self._fitted = False
        self.execution_eligible = False

    def fit(self, X_lob: np.ndarray, y_labels: np.ndarray) -> "DeepLOBForecaster":
        """Fit on (N, lookback, 4*levels) L2 order book windows and {0,1,2} labels."""
        x = np.asarray(X_lob, dtype=np.float32)
        y = np.asarray(y_labels, dtype=np.int64)
        if x.ndim != 3 or x.shape[2] != 4 * self.levels or len(x) != len(y) or len(x) < 8:
            raise ValueError("Invalid DeepLOB training shapes")
        torch.manual_seed(self.seed)
        self.mean_ = np.mean(x, axis=(0, 1), keepdims=True)
        self.std_ = np.maximum(np.std(x, axis=(0, 1), keepdims=True), 1e-5)
        xn = torch.tensor((x - self.mean_) / self.std_, dtype=torch.float32)
        yt = torch.tensor(y, dtype=torch.long)

        opt = torch.optim.AdamW(self.module.parameters(), lr=self.lr, weight_decay=1e-4)
        self.module.train(True)
        for _ in range(self.epochs):
            opt.zero_grad(set_to_none=True)
            loss = F.cross_entropy(self.module(xn), yt)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(self.module.parameters(), 1.0)
            opt.step()
        self.module.train(False)
        self._fitted = True
        return self

    def predict_proba(self, X_lob: np.ndarray) -> np.ndarray:
        if not self._fitted or self.mean_ is None or self.std_ is None:
            raise ValueError("DeepLOBForecaster must be fitted before predict_proba")
        x = np.asarray(X_lob, dtype=np.float32)
        xn = torch.tensor((x - self.mean_) / self.std_, dtype=torch.float32)
        self.module.train(False)
        with torch.inference_mode():
            return F.softmax(self.module(xn), dim=-1).cpu().numpy()


class NHiTSForecaster(_SequenceForecaster):
    """Multi-rate hierarchical residual interpolation network (N-HiTS inspired)."""

    name = "nhits"

    def __init__(
        self,
        lookback: int = 20,
        hidden: int = 32,
        epochs: int = 12,
        lr: float = 3e-3,
        *,
        batch_size: int = 64,
        patience: int = 6,
        seed: int = 0,
        dropout: float = 0.1,
        loss_type: str = "huber",
        device: str = "cpu",
    ) -> None:
        self._configure(lookback, epochs, lr, batch_size, patience, seed, loss_type=loss_type, device=device)
        # Stack 1: coarse pooled trend (pool=4), Stack 2: medium (pool=2), Stack 3: fine (pool=1)
        self._pools = (4, 2, 1)
        blocks = []
        for p in self._pools:
            d_in = max(1, math.ceil(lookback / p))
            blocks.append(
                nn.Sequential(
                    nn.Linear(d_in, hidden),
                    nn.LayerNorm(hidden),
                    nn.GELU(),
                    nn.Dropout(dropout),
                    nn.Linear(hidden, 1),
                )
            )
        self._stacks = nn.ModuleList(blocks)

    def _modules(self):
        return (self._stacks,)

    def _forward(self, X: torch.Tensor) -> torch.Tensor:
        last = X[:, -1:]
        local_vol = _window_local_vol(X).unsqueeze(-1)
        anchored = ((X - last) / local_vol).clamp(-10.0, 10.0)
        delta = torch.zeros((X.shape[0], 1), device=X.device, dtype=X.dtype)
        for p, stack in zip(self._pools, self._stacks):
            if p > 1:
                pooled = F.avg_pool1d(anchored.unsqueeze(1), kernel_size=p, stride=p, ceil_mode=True).squeeze(1)
            else:
                pooled = anchored
            delta = delta + stack(pooled)
        return last.squeeze(-1) + (delta * local_vol).squeeze(-1)


class QuantileNeuralForecaster:
    """Monotone multi-quantile neural forecaster [0.05, 0.50, 0.95] using pinball loss."""

    name = "quantile_nn"

    def __init__(
        self,
        lookback: int = 20,
        hidden: int = 32,
        quantiles: tuple[float, ...] = (0.05, 0.50, 0.95),
        epochs: int = 12,
        lr: float = 3e-3,
        seed: int = 7,
    ) -> None:
        self.lookback = int(lookback)
        self.quantiles = tuple(quantiles)
        self.epochs = int(epochs)
        self.lr = float(lr)
        self.seed = int(seed)
        self._stem = nn.Sequential(
            nn.Linear(7, hidden),
            nn.LayerNorm(hidden),
            nn.GELU(),
        )
        self._gru = nn.GRU(hidden, hidden, batch_first=True)
        # Predict q_0 + positive softplus increments so quantiles are guaranteed non-crossing
        self._head = nn.Linear(hidden, len(self.quantiles))
        self._mu = 0.0
        self._sd = 1.0
        self._fitted = False
        self.execution_eligible = False

    def _forward(self, X: torch.Tensor) -> torch.Tensor:
        feats = _causal_seq_features(X)
        h = self._stem(feats)
        seq, _ = self._gru(h)
        raw = self._head(seq[:, -1, :]) * _window_local_vol(X).unsqueeze(-1)
        q0 = X[:, -1:] + raw[:, :1]
        if raw.shape[1] == 1:
            return q0
        increments = F.softplus(raw[:, 1:]) + 1e-5
        qs = [q0]
        for i in range(increments.shape[1]):
            qs.append(qs[-1] + increments[:, i : i + 1])
        return torch.cat(qs, dim=-1)

    def fit(self, series: Sequence[float]) -> "QuantileNeuralForecaster":
        arr = np.asarray(series, dtype=np.float64)
        if len(arr) <= self.lookback + 4 or not np.isfinite(arr).all():
            raise ValueError("Series too short for QuantileNeuralForecaster")
        torch.manual_seed(self.seed)
        self._mu = float(np.mean(arr))
        self._sd = max(float(np.std(arr)), 1e-6)
        z = (arr - self._mu) / self._sd
        X = torch.tensor(np.stack([z[i : i + self.lookback] for i in range(len(z) - self.lookback)]), dtype=torch.float32)
        y = torch.tensor(z[self.lookback :], dtype=torch.float32).unsqueeze(-1)

        params = list(self._stem.parameters()) + list(self._gru.parameters()) + list(self._head.parameters())
        opt = torch.optim.AdamW(params, lr=self.lr, weight_decay=1e-3)
        q_t = torch.tensor(self.quantiles, dtype=torch.float32).view(1, -1)
        self._stem.train(True)
        self._gru.train(True)
        for _ in range(self.epochs):
            opt.zero_grad(set_to_none=True)
            preds = self._forward(X)
            err = y - preds
            pinball = torch.maximum(q_t * err, (q_t - 1.0) * err).mean()
            pinball.backward()
            torch.nn.utils.clip_grad_norm_(params, 1.0)
            opt.step()
        self._stem.train(False)
        self._gru.train(False)
        self._fitted = True
        return self

    def predict_quantiles(self, recent: Sequence[float]) -> dict[float, float]:
        if not self._fitted:
            raise ValueError("QuantileNeuralForecaster must be fitted first")
        arr = np.asarray(recent, dtype=np.float64)[-self.lookback :]
        z = torch.tensor(((arr - self._mu) / self._sd).reshape(1, -1), dtype=torch.float32)
        with torch.inference_mode():
            qs = self._forward(z).squeeze(0).cpu().numpy() * self._sd + self._mu
        return {q: float(v) for q, v in zip(self.quantiles, qs)}


__all__ = ["DeepLOBForecaster", "NHiTSForecaster", "QuantileNeuralForecaster"]
