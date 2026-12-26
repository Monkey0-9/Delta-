"""Institutional CPU/CUDA sequence regressors with train-only scaling and validation selection.

All neural forecasters operate in shift-invariant residual space over persistence
using purely causal intra-window quantitative features (multi-scale momentum,
running-mean deviation, causal realized volatility, and volatility-adjusted return).
Validation targets are strictly later than training targets. These research
models require independent out-of-sample evaluation before promotion.
"""
from __future__ import annotations

import copy
import math

import numpy as np


def _series(values: np.ndarray) -> np.ndarray:
    s = np.asarray(values, dtype=np.float64)
    if s.ndim != 1 or not len(s) or not np.isfinite(s).all():
        raise ValueError("need a non-empty, finite 1D series.")
    return s


def _windows(series: np.ndarray, lookback: int, mu: float, sd: float):
    """Build windows using scaler statistics fitted only on training data."""
    import torch

    s = _series(series)
    if lookback < 2 or len(s) <= lookback:
        raise ValueError("need series longer than lookback >= 2.")
    if not math.isfinite(mu) or not math.isfinite(sd) or sd <= 0:
        raise ValueError("scaler must have finite mean and positive standard deviation.")
    z = (s - mu) / sd
    X = np.stack([z[i:i + lookback] for i in range(len(z) - lookback)])
    return torch.tensor(X, dtype=torch.float32), torch.tensor(z[lookback:], dtype=torch.float32)


def _fit_stats(train: np.ndarray) -> tuple[float, float]:
    s = _series(train)
    mu, sd = float(s.mean()), float(s.std())
    if not math.isfinite(mu) or not math.isfinite(sd) or sd <= 0:
        raise ValueError("training statistics must be finite with nonzero variance.")
    return mu, sd


def train_val_split(series: np.ndarray, val_frac: float = 0.2) -> tuple[np.ndarray, np.ndarray]:
    s = _series(series)
    if not 0.0 < val_frac < 0.5:
        raise ValueError("val_frac must be in (0, 0.5).")
    cut = int(len(s) * (1.0 - val_frac))
    return s[:cut], s[cut:]


def _seeded(seed: int = 0) -> None:
    import torch

    torch.manual_seed(seed)
    torch.set_num_threads(1)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False


def _causal_seq_features(X):
    """Build (B, L, 7) strictly causal, level-invariant features from (B, L) windows."""
    import torch

    B, L = X.shape
    diff1 = torch.zeros_like(X)
    diff1[:, 1:] = X[:, 1:] - X[:, :-1]

    k3 = min(3, L - 1)
    diff3 = torch.zeros_like(X)
    if k3 >= 1:
        diff3[:, k3:] = X[:, k3:] - X[:, :-k3]

    # Causal cumulative mean and causal RMS volatility inside the window
    steps = torch.arange(1, L + 1, device=X.device, dtype=X.dtype).unsqueeze(0)
    causal_mean = torch.cumsum(X, dim=1) / steps
    dev_mean = X - causal_mean

    causal_var = torch.cumsum(diff1 * diff1, dim=1) / steps
    causal_vol = torch.sqrt(causal_var + 1e-8)
    # Scale-invariant causal features: normalize by causal running volatility
    # so 100-year compounding never distorts feature magnitudes across decades.
    inv_scale = 1.0 / (causal_vol + 1e-4)
    norm_diff1 = (diff1 * inv_scale).clamp(-10.0, 10.0)
    norm_diff3 = (diff3 * inv_scale).clamp(-10.0, 10.0)
    norm_dev = (dev_mean * inv_scale).clamp(-10.0, 10.0)
    log_vol = torch.log1p(causal_vol)
    vol_adj_ret = (diff1 / (causal_vol + 1e-3)).clamp(-10.0, 10.0)

    # Causal EMA(3) - EMA(10) momentum spread normalized by causal volatility
    alpha_fast, alpha_slow = 2.0 / 4.0, 2.0 / 11.0
    ema_fast = X[:, :1].clone()
    ema_slow = X[:, :1].clone()
    ema_spread_cols = [torch.zeros_like(X[:, :1])]
    for t in range(1, L):
        xt = X[:, t:t + 1]
        ema_fast = alpha_fast * xt + (1.0 - alpha_fast) * ema_fast
        ema_slow = alpha_slow * xt + (1.0 - alpha_slow) * ema_slow
        ema_spread_cols.append(ema_fast - ema_slow)
    ema_spread = (torch.cat(ema_spread_cols, dim=1) * inv_scale).clamp(-10.0, 10.0)

    # Causal RSI-like directional pressure in [-1, 1]
    pos_cum = torch.cumsum(torch.clamp(diff1, min=0.0), dim=1)
    neg_cum = torch.cumsum(torch.clamp(-diff1, min=0.0), dim=1)
    rsi_like = (pos_cum - neg_cum) / (pos_cum + neg_cum + 1e-4)

    return torch.stack(
        [norm_diff1, norm_diff3, norm_dev, log_vol, vol_adj_ret, ema_spread, rsi_like],
        dim=-1,
    )


def _window_local_vol(X):
    """Causal per-window RMS step volatility for scale-invariant residual heads."""
    import torch

    diffs = X[:, 1:] - X[:, :-1]
    return torch.sqrt((diffs * diffs).mean(dim=1) + 1e-8).clamp(min=1e-4)


class _SequenceForecaster:
    def _configure(
        self,
        lookback,
        epochs,
        lr,
        batch_size,
        patience,
        seed,
        loss_type: str = "mse",
        device: str = "cpu",
    ):
        for name, value, minimum in (("lookback", lookback, 2), ("epochs", epochs, 1),
                                     ("batch_size", batch_size, 1), ("patience", patience, 1)):
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise ValueError(f"{name} must be an integer >= {minimum}.")
        if not math.isfinite(lr) or lr <= 0:
            raise ValueError("lr must be positive and finite.")
        if loss_type not in ("mse", "huber"):
            raise ValueError("loss_type must be 'mse' or 'huber'.")
        self._lookback, self._epochs, self._lr = lookback, epochs, lr
        self._batch_size, self._patience, self._seed = batch_size, patience, seed
        self._loss_type = loss_type
        self._device_pref = device
        self._fitted = False
        self._mu, self._sd = 0.0, 1.0
        self.history_: list[dict[str, float]] = []
        _seeded(seed)

    def _resolve_device(self, n_samples: int):
        import torch

        if self._device_pref == "auto":
            if n_samples >= 512 and torch.cuda.is_available():
                return torch.device("cuda")
            return torch.device("cpu")
        return torch.device(self._device_pref)

    def _modules(self):
        raise NotImplementedError

    def _forward(self, X):
        raise NotImplementedError

    def _mode(self, training: bool):
        for module in self._modules():
            module.train(training)

    def _to_device(self, device):
        for module in self._modules():
            module.to(device)

    def fit(self, series: np.ndarray, val_frac: float = 0.2, *, validation_series=None,
            validation_context=None):
        import torch

        self._fitted = False
        self.history_ = []
        train, validation = (train_val_split(series, val_frac) if validation_series is None
                             else (_series(series), _series(validation_series)))
        if validation_context is not None:
            if validation_series is None:
                raise ValueError("validation_context requires explicit validation_series.")
            context = _series(validation_context)
            if len(context) != self._lookback:
                raise ValueError("validation_context must contain exactly lookback observations.")
        else:
            context = train[-self._lookback:]
        self._mu, self._sd = _fit_stats(train)
        X, y = _windows(train, self._lookback, self._mu, self._sd)
        # Historical context may cross the boundary; validation targets never do.
        Xv, yv = _windows(np.concatenate([context, validation]),
                         self._lookback, self._mu, self._sd)
        _seeded(self._seed)
        device = self._resolve_device(len(X))
        self._to_device(device)
        X, y = X.to(device), y.to(device)
        Xv, yv = Xv.to(device), yv.to(device)

        params = [p for m in self._modules() for p in m.parameters()]
        opt = torch.optim.AdamW(params, lr=self._lr, weight_decay=5e-3)
        scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
            opt, T_max=max(1, self._epochs), eta_min=self._lr * 0.05
        )
        best_loss, stale, best_state = float("inf"), 0, None
        for epoch in range(self._epochs):
            self._mode(True)
            total_mse = 0.0
            gen = torch.Generator(device="cpu").manual_seed(self._seed + epoch + 1)
            perm = torch.randperm(len(X), generator=gen).to(X.device)
            X_ep, y_ep = X[perm], y[perm]
            for start in range(0, len(X_ep), self._batch_size):
                xb, yb = X_ep[start:start + self._batch_size], y_ep[start:start + self._batch_size]
                opt.zero_grad(set_to_none=True)
                pred = self._forward(xb)
                if self._loss_type == "huber":
                    loss = torch.nn.functional.smooth_l1_loss(pred, yb, beta=0.5)
                    with torch.no_grad():
                        mse_batch = torch.nn.functional.mse_loss(pred, yb).item()
                else:
                    loss = torch.nn.functional.mse_loss(pred, yb)
                    mse_batch = loss.item()
                if not torch.isfinite(loss):
                    raise ValueError("non-finite training loss; model unavailable.")
                loss.backward()
                torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True)
                opt.step()
                total_mse += mse_batch * len(xb)
            scheduler.step()
            self._mode(False)
            with torch.no_grad():
                val_total = 0.0
                for start in range(0, len(Xv), self._batch_size):
                    xv, yb = Xv[start:start + self._batch_size], yv[start:start + self._batch_size]
                    val_total += torch.nn.functional.mse_loss(self._forward(xv), yb, reduction="sum").item()
                val_loss = val_total / len(Xv)
            if not math.isfinite(val_loss):
                raise ValueError("non-finite validation loss; model unavailable.")
            self.history_.append({"epoch": epoch + 1, "train_mse": total_mse / len(X),
                                  "validation_mse": val_loss})
            if val_loss < best_loss:
                best_loss, stale = val_loss, 0
                best_state = [copy.deepcopy(m.state_dict()) for m in self._modules()]
                self.best_epoch_ = epoch + 1
            else:
                stale += 1
                if stale >= self._patience:
                    break
        for module, state in zip(self._modules(), best_state):
            module.load_state_dict(state)
        self._to_device(torch.device("cpu"))
        self.validation_mse_ = best_loss * self._sd ** 2
        self._mode(False)
        self._fitted = True
        return self

    def fine_tune(
        self,
        series: np.ndarray,
        val_frac: float = 0.2,
        *,
        epochs: int = 6,
        lr_scale: float = 0.25,
        validation_series=None,
        validation_context=None,
    ):
        """Fine-tune an already-fitted network on new regime data with lower LR & cosine decay."""
        import torch

        if not self._fitted:
            raise ValueError("fine_tune requires an already-fitted model.")
        if epochs < 1 or not math.isfinite(lr_scale) or lr_scale <= 0:
            raise ValueError("epochs >= 1 and positive finite lr_scale required.")
        train, validation = (
            train_val_split(series, val_frac)
            if validation_series is None
            else (_series(series), _series(validation_series))
        )
        if validation_context is not None:
            context = _series(validation_context)
            if len(context) != self._lookback:
                raise ValueError("validation_context must contain exactly lookback observations.")
        else:
            context = train[-self._lookback:]
        X, y = _windows(train, self._lookback, self._mu, self._sd)
        Xv, yv = _windows(np.concatenate([context, validation]), self._lookback, self._mu, self._sd)
        device = self._resolve_device(len(X))
        self._to_device(device)
        X, y = X.to(device), y.to(device)
        Xv, yv = Xv.to(device), yv.to(device)

        params = [p for m in self._modules() for p in m.parameters()]
        ft_lr = self._lr * lr_scale
        opt = torch.optim.AdamW(params, lr=ft_lr, weight_decay=5e-3)
        scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
            opt, T_max=max(1, epochs), eta_min=ft_lr * 0.05
        )
        best_loss = float("inf")
        best_state = [copy.deepcopy(m.state_dict()) for m in self._modules()]
        stale = 0
        for epoch in range(epochs):
            self._mode(True)
            total_mse = 0.0
            gen = torch.Generator(device="cpu").manual_seed(self._seed + 1000 + epoch)
            perm = torch.randperm(len(X), generator=gen).to(X.device)
            X_ep, y_ep = X[perm], y[perm]
            for start in range(0, len(X_ep), self._batch_size):
                xb, yb = X_ep[start:start + self._batch_size], y_ep[start:start + self._batch_size]
                opt.zero_grad(set_to_none=True)
                pred = self._forward(xb)
                loss = (
                    torch.nn.functional.smooth_l1_loss(pred, yb, beta=0.5)
                    if self._loss_type == "huber"
                    else torch.nn.functional.mse_loss(pred, yb)
                )
                if not torch.isfinite(loss):
                    raise ValueError("non-finite fine-tuning loss; model unavailable.")
                loss.backward()
                torch.nn.utils.clip_grad_norm_(params, 1.0, error_if_nonfinite=True)
                opt.step()
                with torch.no_grad():
                    total_mse += torch.nn.functional.mse_loss(pred, yb).item() * len(xb)
            scheduler.step()
            self._mode(False)
            with torch.no_grad():
                val_total = 0.0
                for start in range(0, len(Xv), self._batch_size):
                    xv, yb = Xv[start:start + self._batch_size], yv[start:start + self._batch_size]
                    val_total += torch.nn.functional.mse_loss(self._forward(xv), yb, reduction="sum").item()
                val_loss = val_total / len(Xv)
            self.history_.append({"epoch": len(self.history_) + 1, "train_mse": total_mse / len(X),
                                  "validation_mse": val_loss})
            if val_loss < best_loss:
                best_loss, stale = val_loss, 0
                best_state = [copy.deepcopy(m.state_dict()) for m in self._modules()]
                self.best_epoch_ = len(self.history_)
            else:
                stale += 1
                if stale >= self._patience:
                    break
        for module, state in zip(self._modules(), best_state):
            module.load_state_dict(state)
        self._to_device(torch.device("cpu"))
        self.validation_mse_ = best_loss * self._sd ** 2
        self._mode(False)
        return self

    def predict_next(self, recent: np.ndarray) -> float:
        import torch

        if not self._fitted:
            raise ValueError("model not fitted.")
        r = _series(recent)
        if len(r) < self._lookback:
            raise ValueError("recent shorter than lookback.")
        z = (r[-self._lookback:] - self._mu) / self._sd
        self._mode(False)
        with torch.no_grad():
            prediction = self._forward(torch.tensor(z, dtype=torch.float32).reshape(1, -1)).item()
        result = float(prediction * self._sd + self._mu)
        if not math.isfinite(result):
            raise ValueError("non-finite prediction; model unavailable.")
        return result

    def predict_windows(self, windows: np.ndarray, *, batch_size: int = 256) -> np.ndarray:
        """Forecast one next observation per historical window, in bounded batches.

        Each row must contain exactly lookback observations ending before its
        target. Batching does not share information between rows or refit scaling.
        """
        import torch

        if not self._fitted:
            raise ValueError("model not fitted.")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise ValueError("batch_size must be a positive integer.")
        windows = np.asarray(windows, dtype=np.float64)
        if windows.ndim != 2 or windows.shape[1] != self._lookback:
            raise ValueError("windows must have shape (samples, lookback).")
        self._mode(False)
        predictions = np.empty(len(windows), dtype=np.float64)
        with torch.inference_mode():
            for start in range(0, len(windows), batch_size):
                batch = windows[start:start + batch_size]
                if not np.isfinite(batch).all():
                    raise ValueError("windows must be finite.")
                z = (batch - self._mu) / self._sd
                output = self._forward(torch.tensor(z, dtype=torch.float32))
                if output.shape != (len(batch),):
                    raise ValueError("prediction shape does not match windows.")
                predictions[start:start + len(batch)] = (
                    output.cpu().numpy().astype(np.float64) * self._sd + self._mu
                )
        if not np.isfinite(predictions).all():
            raise ValueError("non-finite prediction; model unavailable.")
        return predictions

    def predict_history(self, series: np.ndarray, *, start: int,
                        batch_size: int = 256) -> np.ndarray:
        """Rolling one-step forecasts for series[start:], using observed past only.

        This is teacher-forced historical evaluation, not a recursive multi-step
        projection. The target at i is excluded from the window [i-lookback:i].
        """
        values = _series(series)
        if (isinstance(start, bool) or not isinstance(start, int)
                or not self._lookback <= start <= len(values)):
            raise ValueError("start must be between lookback and series length.")
        windows = np.lib.stride_tricks.sliding_window_view(values, self._lookback)
        return self.predict_windows(windows[start - self._lookback:-1], batch_size=batch_size)


class LSTMForecaster(_SequenceForecaster):
    name = "lstm"

    def __init__(self, lookback: int = 20, hidden: int = 32, epochs: int = 10,
                 lr: float = 0.005, *, batch_size: int = 64, patience: int = 6,
                 seed: int = 0, dropout: float = 0.1, loss_type: str = "mse",
                 device: str = "cpu"):
        self._configure(lookback, epochs, lr, batch_size, patience, seed,
                        loss_type=loss_type, device=device)
        import torch.nn as nn

        if hidden < 1:
            raise ValueError("hidden must be positive.")
        self._in_proj = nn.Sequential(
            nn.Linear(7, hidden),
            nn.LayerNorm(hidden),
            nn.GELU(),
        )
        self._lstm = nn.LSTM(input_size=hidden, hidden_size=hidden, num_layers=2,
                             dropout=dropout, batch_first=True)
        self._norm = nn.LayerNorm(hidden)
        self._head = nn.Linear(hidden, 1)
        nn.init.normal_(self._head.weight, mean=0.0, std=0.02)
        nn.init.zeros_(self._head.bias)

    def _modules(self):
        return self._in_proj, self._lstm, self._norm, self._head

    def _forward(self, X):
        feats = _causal_seq_features(X)
        h = self._in_proj(feats)
        out, _ = self._lstm(h)
        delta = self._head(self._norm(out[:, -1, :] + h[:, -1, :])).squeeze(-1) * _window_local_vol(X)
        return X[:, -1] + delta


class TransformerForecaster(_SequenceForecaster):
    name = "transformer"

    def __init__(self, lookback: int = 20, d_model: int = 32, nhead: int = 4,
                 layers: int = 2, epochs: int = 10, lr: float = 0.003, *,
                 batch_size: int = 64, patience: int = 6, seed: int = 0,
                 dropout: float = 0.1, loss_type: str = "mse", device: str = "cpu"):
        self._configure(lookback, epochs, lr, batch_size, patience, seed,
                        loss_type=loss_type, device=device)
        import torch
        import torch.nn as nn

        if nhead < 1 or d_model < 1 or layers < 1 or d_model % nhead != 0:
            raise ValueError("positive dimensions required; d_model must be divisible by nhead.")
        layer = nn.TransformerEncoderLayer(
            d_model=d_model, nhead=nhead, batch_first=True,
            dim_feedforward=4 * d_model, dropout=dropout,
            activation="gelu", norm_first=True,
        )
        self._enc = nn.TransformerEncoder(layer, num_layers=layers, enable_nested_tensor=False)
        self._in = nn.Linear(7, d_model)
        self._norm = nn.LayerNorm(d_model)
        self._head = nn.Linear(d_model, 1)
        nn.init.normal_(self._head.weight, mean=0.0, std=0.02)
        nn.init.zeros_(self._head.bias)

        position = torch.arange(lookback, dtype=torch.float32).unsqueeze(1)
        frequency = torch.exp(torch.arange(0, d_model, 2, dtype=torch.float32)
                              * (-math.log(10000.0) / d_model))
        encoding = torch.zeros(lookback, d_model)
        encoding[:, 0::2] = torch.sin(position * frequency)
        cos_cols = encoding[:, 1::2].shape[1]
        encoding[:, 1::2] = torch.cos(position * frequency[:cos_cols])
        self._position = encoding.unsqueeze(0)
        self._causal_mask = nn.Transformer.generate_square_subsequent_mask(lookback)

    def _modules(self):
        return self._enc, self._in, self._norm, self._head

    def _forward(self, X):
        L = X.shape[1]
        feats = _causal_seq_features(X)
        pos = self._position[:, :L].to(X.device, dtype=X.dtype)
        mask = self._causal_mask[:L, :L].to(X.device, dtype=X.dtype)
        h = self._in(feats) + pos
        h = self._enc(h, mask=mask, is_causal=True)
        delta = self._head(self._norm(h[:, -1, :])).squeeze(-1) * _window_local_vol(X)
        return X[:, -1] + delta


class TCNForecaster(_SequenceForecaster):
    """Dilated causal Temporal Convolutional Network with residual skip over persistence."""

    name = "tcn"

    def __init__(self, lookback: int = 20, channels: int = 32, kernel_size: int = 3,
                 levels: int = 3, epochs: int = 10, lr: float = 0.004, *,
                 batch_size: int = 64, patience: int = 6, seed: int = 0,
                 dropout: float = 0.1, loss_type: str = "mse", device: str = "cpu"):
        self._configure(lookback, epochs, lr, batch_size, patience, seed,
                        loss_type=loss_type, device=device)
        import torch.nn as nn

        if channels < 2 or kernel_size < 2 or levels < 1:
            raise ValueError("channels >= 2, kernel_size >= 2, levels >= 1 required.")
        self._stem = nn.Conv1d(7, channels, kernel_size=1)
        blocks = []
        for lvl in range(levels):
            dilation = 2 ** lvl
            pad = (kernel_size - 1) * dilation
            blocks.append(_CausalTCNBlock(channels, kernel_size, dilation, pad, dropout))
        self._blocks = nn.ModuleList(blocks)
        self._norm = nn.LayerNorm(channels)
        self._head = nn.Linear(channels, 1)
        nn.init.normal_(self._head.weight, mean=0.0, std=0.02)
        nn.init.zeros_(self._head.bias)

    def _modules(self):
        return self._stem, self._blocks, self._norm, self._head

    def _forward(self, X):
        feats = _causal_seq_features(X).transpose(1, 2)  # (B, 5, L)
        h = self._stem(feats)
        for blk in self._blocks:
            h = blk(h)
        last = self._norm(h[:, :, -1])
        delta = self._head(last).squeeze(-1) * _window_local_vol(X)
        return X[:, -1] + delta


def _CausalTCNBlock(channels: int, kernel_size: int, dilation: int, pad: int, dropout: float):
    import torch.nn as nn

    class _Block(nn.Module):
        def __init__(self):
            super().__init__()
            self.pad = pad
            self.conv1 = nn.Conv1d(channels, channels, kernel_size, dilation=dilation, padding=pad)
            self.act = nn.GELU()
            self.drop = nn.Dropout(dropout)
            self.conv2 = nn.Conv1d(channels, channels, kernel_size, dilation=dilation, padding=pad)

        def forward(self, x):
            y = self.conv1(x)
            if self.pad > 0:
                y = y[:, :, :-self.pad]
            y = self.drop(self.act(y))
            y = self.conv2(y)
            if self.pad > 0:
                y = y[:, :, :-self.pad]
            return x + self.drop(self.act(y))

    return _Block()


class NLinearForecaster(_SequenceForecaster):
    """Normalized Linear + Gated Residual Forecaster (LTSF-NLinear inspired).

    Subtracts the last lookback observation to enforce shift invariance, blends
    a direct linear projection over anchored differences with a gated MLP residual,
    and anchors back onto X[:, -1].
    """

    name = "nlinear"

    def __init__(self, lookback: int = 20, hidden: int = 32, epochs: int = 15,
                 lr: float = 0.005, *, batch_size: int = 64, patience: int = 6,
                 seed: int = 0, dropout: float = 0.1, loss_type: str = "mse",
                 device: str = "cpu"):
        self._configure(lookback, epochs, lr, batch_size, patience, seed,
                        loss_type=loss_type, device=device)
        import torch.nn as nn

        if hidden < 2:
            raise ValueError("hidden must be >= 2.")
        self._linear = nn.Linear(lookback, 1)
        self._mlp = nn.Sequential(
            nn.Linear(lookback, hidden),
            nn.LayerNorm(hidden),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(hidden, 1),
        )
        nn.init.zeros_(self._linear.weight)
        nn.init.zeros_(self._linear.bias)
        nn.init.normal_(self._mlp[-1].weight, mean=0.0, std=0.02)
        nn.init.zeros_(self._mlp[-1].bias)

    def _modules(self):
        return self._linear, self._mlp

    def _forward(self, X):
        last = X[:, -1:]
        local_vol = _window_local_vol(X).unsqueeze(-1)
        anchored = ((X - last) / local_vol).clamp(-10.0, 10.0)  # shift- & scale-invariant
        delta = (0.5 * self._linear(anchored) + 0.5 * self._mlp(anchored)) * local_vol
        return last.squeeze(-1) + delta.squeeze(-1)


class GRUAttentionForecaster(_SequenceForecaster):
    """GRU backbone with causal multi-head temporal attention pooling and persistence skip."""

    name = "gru_attn"

    def __init__(self, lookback: int = 20, hidden: int = 32, nhead: int = 4,
                 epochs: int = 10, lr: float = 0.004, *, batch_size: int = 64,
                 patience: int = 6, seed: int = 0, dropout: float = 0.1,
                 loss_type: str = "mse", device: str = "cpu"):
        self._configure(lookback, epochs, lr, batch_size, patience, seed,
                        loss_type=loss_type, device=device)
        import torch.nn as nn

        if hidden < 2 or nhead < 1 or hidden % nhead != 0:
            raise ValueError("hidden >= 2, nhead >= 1, and hidden % nhead == 0 required.")
        self._in = nn.Sequential(nn.Linear(7, hidden), nn.LayerNorm(hidden), nn.GELU())
        self._gru = nn.GRU(input_size=hidden, hidden_size=hidden, batch_first=True)
        self._attn = nn.MultiheadAttention(embed_dim=hidden, num_heads=nhead,
                                           dropout=dropout, batch_first=True)
        self._norm = nn.LayerNorm(hidden)
        self._head = nn.Linear(hidden, 1)
        nn.init.normal_(self._head.weight, mean=0.0, std=0.02)
        nn.init.zeros_(self._head.bias)

    def _modules(self):
        return self._in, self._gru, self._attn, self._norm, self._head

    def _forward(self, X):
        feats = _causal_seq_features(X)
        h = self._in(feats)
        seq, _ = self._gru(h)
        q = seq[:, -1:, :]
        ctx, _ = self._attn(q, seq, seq, need_weights=False)
        pooled = self._norm(q[:, 0, :] + ctx[:, 0, :])
        delta = self._head(pooled).squeeze(-1) * _window_local_vol(X)
        return X[:, -1] + delta


def ensemble_validation_weights(val_mses: dict[str, float], temperature: float = 1.0) -> dict[str, float]:
    """Compute inverse-validation-MSE softmax weights across candidate forecasters."""
    if not val_mses:
        raise ValueError("val_mses must be non-empty")
    vals = np.array([max(float(v), 1e-12) for v in val_mses.values()], dtype=np.float64)
    med = float(np.median(vals)) or 1.0
    scores = -vals / (med * max(float(temperature), 1e-3))
    scores -= np.max(scores)
    exps = np.exp(scores)
    probs = exps / np.sum(exps)
    return {name: float(w) for name, w in zip(val_mses.keys(), probs)}
