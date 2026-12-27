"""DELTA-QF: Quantitative Financial Multimodal Regime-Aware Neural Network.

Architecture (master plan Section 3):
  - Multi-asset input (B, A, L, F) + causal regime state vector (B, R)
  - Causal Dilated TCN branch (local patterns)
  - PatchTST-style Patch Transformer branch (long-range dynamics)
  - Cross-Asset Graph Attention (GAT) layer (cross-asset dependencies)
  - Regime-Conditioned Mixture of Experts (4 experts: momentum, mean-reversion,
    volatility, liquidity/factor) with epistemic disagreement uncertainty
  - Probabilistic Multi-Horizon Heads: return_mean, rank_score, vol_pred,
    direction_prob, tail_prob, uncertainty
  - Multi-task loss: L = l1*L_return + l2*L_rank + l3*L_vol + l4*L_tail + l5*L_cal
  - Versioned checkpoint infrastructure (strict schema + SHA-256 integrity)

Strictly analytical (`execution_eligible = False`).
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F


DELTA_QF_VERSION = "delta-qf-v1.1"


@dataclass(frozen=True, slots=True)
class DeltaQFConfig:
    n_features: int = 12
    n_horizons: int = 3
    regime_dim: int = 8
    lookback: int = 64
    d_model: int = 128
    tcn_levels: int = 3
    temporal_layers: int = 3
    patch_len: int = 4
    n_heads: int = 4
    n_experts: int = 4
    quantiles: tuple[float, ...] = (0.10, 0.50, 0.90)
    dropout: float = 0.1
    lr: float = 3e-4
    weight_decay: float = 1e-3
    epochs: int = 20
    batch_size: int = 8
    patience: int = 5
    use_amp: bool = True
    seed: int = 7
    device: str = "cpu"
    lambda_return: float = 1.0
    lambda_rank: float = 0.35
    lambda_vol: float = 0.35
    lambda_tail: float = 0.25
    lambda_calibration: float = 0.25
    lambda_quantile: float = 0.35


class _CausalConvBlock(nn.Module):
    def __init__(self, channels: int, kernel_size: int, dilation: int, dropout: float) -> None:
        super().__init__()
        self.pad = (kernel_size - 1) * dilation
        self.conv1 = nn.Conv1d(channels, channels, kernel_size, dilation=dilation, padding=self.pad)
        self.conv2 = nn.Conv1d(channels, channels, kernel_size, dilation=dilation, padding=self.pad)
        self.act = nn.GELU()
        self.drop = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        y = self.conv1(x)
        if self.pad > 0:
            y = y[:, :, :-self.pad]
        y = self.drop(self.act(y))
        y = self.conv2(y)
        if self.pad > 0:
            y = y[:, :, :-self.pad]
        return x + self.drop(self.act(y))


class _PatchTransformerBranch(nn.Module):
    """PatchTST-inspired non-overlapping patch tokenizer + causal TransformerEncoder."""

    def __init__(self, n_features: int, d_model: int, patch_len: int, n_heads: int, dropout: float, temporal_layers: int = 3) -> None:
        super().__init__()
        self.patch_len = max(2, patch_len)
        self.proj = nn.Linear(n_features * self.patch_len, d_model)
        enc_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=2 * d_model,
            dropout=dropout,
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.encoder = nn.TransformerEncoder(enc_layer, num_layers=max(1, temporal_layers), enable_nested_tensor=False)
        self.norm = nn.LayerNorm(d_model)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: (N, L, F)
        n_b, l_seq, f_dim = x.shape
        p = self.patch_len
        rem = l_seq % p
        if rem != 0:
            pad_len = p - rem
            x = F.pad(x, (0, 0, pad_len, 0))
        n_patches = x.shape[1] // p
        patches = x.reshape(n_b, n_patches, p * f_dim)
        h = self.proj(patches)
        mask = nn.Transformer.generate_square_subsequent_mask(n_patches, device=x.device, dtype=h.dtype)
        h = self.encoder(h, mask=mask, is_causal=True)
        return self.norm(h[:, -1, :])


class _ExpertHead(nn.Module):
    def __init__(self, d_model: int, dropout: float) -> None:
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(d_model, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model, d_model),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x + self.net(x)


class _DeltaQFModule(nn.Module):
    def __init__(self, cfg: DeltaQFConfig) -> None:
        super().__init__()
        d = cfg.d_model
        # 1. Causal TCN branch
        self.tcn_stem = nn.Conv1d(cfg.n_features, d, kernel_size=1)
        self.tcn_blocks = nn.ModuleList([
            _CausalConvBlock(d, kernel_size=3, dilation=2 ** lvl, dropout=cfg.dropout)
            for lvl in range(cfg.tcn_levels)
        ])
        self.tcn_norm = nn.LayerNorm(d)

        # 2. Patch Transformer branch
        self.patch_branch = _PatchTransformerBranch(
            cfg.n_features, d, cfg.patch_len, cfg.n_heads, cfg.dropout, cfg.temporal_layers
        )

        # Fuse TCN + Patch Transformer per asset
        self.temporal_fuse = nn.Sequential(
            nn.Linear(2 * d, d),
            nn.LayerNorm(d),
            nn.GELU(),
        )

        # 3. Cross-Asset Graph Attention (GAT) across assets
        self.cross_asset_attn = nn.MultiheadAttention(
            embed_dim=d, num_heads=cfg.n_heads, dropout=cfg.dropout, batch_first=True
        )
        self.cross_norm = nn.LayerNorm(d)

        # 4. Regime-conditioned Mixture of Experts (Momentum, MR, Vol, Liquidity)
        self.regime_proj = nn.Sequential(
            nn.Linear(cfg.regime_dim, d),
            nn.LayerNorm(d),
            nn.GELU(),
        )
        self.experts = nn.ModuleList([_ExpertHead(d, cfg.dropout) for _ in range(cfg.n_experts)])
        self.gate = nn.Sequential(
            nn.Linear(2 * d, d),
            nn.GELU(),
            nn.Linear(d, cfg.n_experts),
        )

        # 5. Probabilistic multi-horizon heads
        h = cfg.n_horizons
        q = len(cfg.quantiles)
        self.n_horizons = h
        self.n_quantiles = q
        self.head_ret = nn.Linear(d, h)
        self.head_rank = nn.Linear(d, h)
        self.head_vol = nn.Linear(d, h)
        self.head_dir = nn.Linear(d, h)
        self.head_tail = nn.Linear(d, h)
        self.head_quantiles = nn.Linear(d, h * q)

    def forward(self, x_seq: torch.Tensor, regime_vec: torch.Tensor) -> dict[str, torch.Tensor]:
        # x_seq: (B, A, L, F), regime_vec: (B, R)
        bsz, n_assets, l_seq, f_dim = x_seq.shape
        flat = x_seq.reshape(bsz * n_assets, l_seq, f_dim)

        # Causal TCN
        tcn_in = flat.transpose(1, 2)  # (B*A, F, L)
        h_tcn = self.tcn_stem(tcn_in)
        for blk in self.tcn_blocks:
            h_tcn = blk(h_tcn)
        tcn_last = self.tcn_norm(h_tcn[:, :, -1])

        # Patch Transformer
        patch_last = self.patch_branch(flat)

        # Per-asset fused representation: (B, A, d)
        asset_h = self.temporal_fuse(torch.cat([tcn_last, patch_last], dim=-1)).reshape(bsz, n_assets, -1)

        # Cross-asset Graph Attention
        gat_ctx, _ = self.cross_asset_attn(asset_h, asset_h, asset_h, need_weights=False)
        graph_h = self.cross_norm(asset_h + gat_ctx)  # (B, A, d)

        # Regime-conditioned Mixture of Experts
        reg_emb = self.regime_proj(regime_vec).unsqueeze(1).expand(-1, n_assets, -1)  # (B, A, d)
        gate_logits = self.gate(torch.cat([graph_h, reg_emb], dim=-1))  # (B, A, E)
        gate_weights = F.softmax(gate_logits, dim=-1)  # (B, A, E)

        expert_stack = torch.stack([exp(graph_h) for exp in self.experts], dim=2)  # (B, A, E, d)
        moe_h = torch.sum(gate_weights.unsqueeze(-1) * expert_stack, dim=2)  # (B, A, d)

        # Epistemic disagreement across experts (for uncertainty & abstention)
        expert_ret = torch.stack([self.head_ret(expert_stack[:, :, e, :]) for e in range(len(self.experts))], dim=2)
        epistemic_std = torch.std(expert_ret, dim=2, unbiased=False)  # (B, A, H)

        ret_mean = self.head_ret(moe_h)
        rank_score = torch.sigmoid(self.head_rank(moe_h))
        vol_pred = F.softplus(self.head_vol(moe_h)) + 1e-4
        dir_logits = self.head_dir(moe_h)
        tail_logits = self.head_tail(moe_h)
        dir_prob = torch.sigmoid(dir_logits)
        tail_prob = torch.sigmoid(tail_logits)
        uncertainty = vol_pred + epistemic_std

        # Monotone quantiles (B, A, H, Q): q_0 + positive softplus increments
        q_raw = self.head_quantiles(moe_h).reshape(bsz, n_assets, self.n_horizons, self.n_quantiles)
        q_0 = q_raw[:, :, :, :1]
        if self.n_quantiles > 1:
            q_inc = F.softplus(q_raw[:, :, :, 1:]) + 1e-5
            q_list = [q_0]
            for qi in range(q_inc.shape[-1]):
                q_list.append(q_list[-1] + q_inc[:, :, :, qi : qi + 1])
            quantiles = torch.cat(q_list, dim=-1)
        else:
            quantiles = q_0

        return {
            "return_mean": ret_mean,
            "quantiles": quantiles,
            "rank_score": rank_score,
            "vol_pred": vol_pred,
            "direction_prob": dir_prob,
            "direction_logits": dir_logits,
            "tail_prob": tail_prob,
            "tail_logits": tail_logits,
            "uncertainty": uncertainty,
            "expert_weights": gate_weights,
        }


class DeltaQFForecaster:
    """Trainable, versioned wrapper around `_DeltaQFModule` with train-only scaling."""

    name = "delta_qf"

    def __init__(self, config: DeltaQFConfig | None = None) -> None:
        self.config = config or DeltaQFConfig()
        torch.manual_seed(self.config.seed)
        self.module = _DeltaQFModule(self.config)
        self.feat_mean_: np.ndarray | None = None
        self.feat_std_: np.ndarray | None = None
        self.ret_scale_: float = 1.0
        self.vol_scale_: float = 1.0
        self.tail_threshold_: float = -0.02
        self.history_: list[dict[str, float]] = []
        self.best_val_loss_: float = float("inf")
        self._fitted: bool = False
        self.execution_eligible: bool = False

    def _compute_loss(
        self,
        out: dict[str, torch.Tensor],
        y_ret: torch.Tensor,
        y_rank: torch.Tensor,
        y_vol: torch.Tensor,
    ) -> torch.Tensor:
        cfg = self.config
        rs = max(self.ret_scale_, 1e-5)
        vs = max(self.vol_scale_, 1e-5)

        y_ret_f = y_ret.float()
        y_rank_f = y_rank.float()
        y_vol_f = y_vol.float()

        l_ret = F.smooth_l1_loss(out["return_mean"].float() / rs, y_ret_f / rs, beta=1.0)
        l_rank = F.mse_loss(out["rank_score"].float(), y_rank_f)
        l_vol = F.smooth_l1_loss(out["vol_pred"].float() / vs, y_vol_f / vs, beta=1.0)
        tail_target = (y_ret_f < self.tail_threshold_).float()
        tail_logits = (
            out["tail_logits"].float()
            if "tail_logits" in out
            else torch.logit(out["tail_prob"].float().clamp(1e-5, 1.0 - 1e-5))
        )
        l_tail = F.binary_cross_entropy_with_logits(tail_logits, tail_target)
        dir_target = (y_ret_f > 0.0).float()
        dir_logits = (
            out["direction_logits"].float()
            if "direction_logits" in out
            else torch.logit(out["direction_prob"].float().clamp(1e-5, 1.0 - 1e-5))
        )
        l_cal = F.binary_cross_entropy_with_logits(dir_logits, dir_target)
        # Pinball loss over monotone quantiles
        q_levels = torch.tensor(cfg.quantiles, device=y_ret.device, dtype=torch.float32).view(1, 1, 1, -1)
        q_err = (y_ret_f.unsqueeze(-1) - out["quantiles"].float()) / rs
        l_quant = torch.maximum(q_levels * q_err, (q_levels - 1.0) * q_err).mean()

        return (
            cfg.lambda_return * l_ret
            + cfg.lambda_rank * l_rank
            + cfg.lambda_vol * l_vol
            + cfg.lambda_tail * l_tail
            + cfg.lambda_calibration * l_cal
            + cfg.lambda_quantile * l_quant
        )

    def _normalize_x(self, x_seq: np.ndarray) -> np.ndarray:
        if self.feat_mean_ is None or self.feat_std_ is None:
            raise ValueError("Scaler not fitted")
        return np.clip((x_seq - self.feat_mean_) / self.feat_std_, -10.0, 10.0).astype(np.float32)

    def fit(
        self,
        X_train: np.ndarray,
        reg_train: np.ndarray,
        y_ret_train: np.ndarray,
        y_rank_train: np.ndarray,
        y_vol_train: np.ndarray,
        X_val: np.ndarray,
        reg_val: np.ndarray,
        y_ret_val: np.ndarray,
        y_rank_val: np.ndarray,
        y_vol_val: np.ndarray,
        *,
        resume_dir: str | Path | None = None,
        dataset_sha256: str = "",
    ) -> "DeltaQFForecaster":
        """Train DELTA-QF with FP16 AMP (CUDA), per-epoch checkpoints & manifest-checked resume."""
        cfg = self.config
        torch.manual_seed(cfg.seed)
        if len(X_train) < 4 or len(X_val) < 1:
            raise ValueError("Insufficient training/validation samples for DELTA-QF")

        # Train-only scaling statistics
        self.feat_mean_ = np.mean(X_train, axis=(0, 1, 2), keepdims=True)
        self.feat_std_ = np.maximum(np.std(X_train, axis=(0, 1, 2), keepdims=True), 1e-5)
        self.ret_scale_ = max(float(np.std(y_ret_train)), 1e-4)
        self.vol_scale_ = max(float(np.mean(y_vol_train)), 1e-4)
        self.tail_threshold_ = float(np.quantile(y_ret_train, 0.10))

        use_cuda = cfg.device == "cuda" and torch.cuda.is_available()
        dev = torch.device("cuda" if use_cuda else "cpu")
        amp_enabled = bool(cfg.use_amp and use_cuda)
        self.module.to(dev)

        x_tr_t = torch.tensor(self._normalize_x(X_train), dtype=torch.float32, device=dev)
        r_tr_t = torch.tensor(reg_train, dtype=torch.float32, device=dev)
        yr_tr_t = torch.tensor(y_ret_train, dtype=torch.float32, device=dev)
        yk_tr_t = torch.tensor(y_rank_train, dtype=torch.float32, device=dev)
        yv_tr_t = torch.tensor(y_vol_train, dtype=torch.float32, device=dev)

        x_va_t = torch.tensor(self._normalize_x(X_val), dtype=torch.float32, device=dev)
        r_va_t = torch.tensor(reg_val, dtype=torch.float32, device=dev)
        yr_va_t = torch.tensor(y_ret_val, dtype=torch.float32, device=dev)
        yk_va_t = torch.tensor(y_rank_val, dtype=torch.float32, device=dev)
        yv_va_t = torch.tensor(y_vol_val, dtype=torch.float32, device=dev)

        opt = torch.optim.AdamW(self.module.parameters(), lr=cfg.lr, weight_decay=cfg.weight_decay)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, cfg.epochs), eta_min=cfg.lr * 0.05)
        scaler = torch.amp.GradScaler("cuda", enabled=amp_enabled)

        self.history_ = []
        best_val = float("inf")
        best_state = copy.deepcopy(self.module.state_dict())
        stale = 0
        start_epoch = 0

        cfg_sha = hashlib.sha256(json.dumps(asdict(cfg), sort_keys=True).encode()).hexdigest()
        r_dir = Path(resume_dir) if resume_dir is not None else None
        if r_dir is not None:
            r_dir.mkdir(parents=True, exist_ok=True)
            manifest_path = r_dir / "resume_manifest.json"
            ckpt_file = r_dir / "epoch_latest.pt"
            if manifest_path.is_file() and ckpt_file.is_file():
                man = json.loads(manifest_path.read_text(encoding="utf-8"))
                if man.get("config_sha256") != cfg_sha or (dataset_sha256 and man.get("dataset_sha256") != dataset_sha256):
                    raise ValueError("Resume manifest mismatch: config or dataset SHA-256 changed")
                blob = torch.load(ckpt_file, map_location=dev, weights_only=False)
                self.module.load_state_dict(blob["model_state"])
                best_state = blob["best_state"]
                opt.load_state_dict(blob["optimizer_state"])
                sched.load_state_dict(blob["scheduler_state"])
                if amp_enabled and "scaler_state" in blob:
                    scaler.load_state_dict(blob["scaler_state"])
                self.history_ = list(blob["history"])
                best_val = float(blob["best_val"])
                stale = int(blob["stale"])
                start_epoch = int(blob["epoch"])

        for ep in range(start_epoch, cfg.epochs):
            self.module.train(True)
            gen = torch.Generator(device="cpu").manual_seed(cfg.seed + ep + 1)
            perm = torch.randperm(len(x_tr_t), generator=gen).to(dev)
            tot_loss = 0.0
            for start in range(0, len(perm), cfg.batch_size):
                idx = perm[start:start + cfg.batch_size]
                opt.zero_grad(set_to_none=True)
                with torch.amp.autocast("cuda", dtype=torch.float16, enabled=amp_enabled):
                    out = self.module(x_tr_t[idx], r_tr_t[idx])
                loss = self._compute_loss(out, yr_tr_t[idx], yk_tr_t[idx], yv_tr_t[idx])
                if not torch.isfinite(loss):
                    raise ValueError("Non-finite DELTA-QF training loss")
                scaler.scale(loss).backward()
                scaler.unscale_(opt)
                # Under FP16 AMP, GradScaler expects occasional inf/nan overflows and skips
                # the optimizer step + reduces the scale in scaler.step/update.
                torch.nn.utils.clip_grad_norm_(
                    self.module.parameters(), 1.0, error_if_nonfinite=not amp_enabled
                )
                scaler.step(opt)
                scaler.update()
                tot_loss += float(loss.item()) * len(idx)
            sched.step()

            self.module.train(False)
            with torch.inference_mode():
                with torch.amp.autocast("cuda", dtype=torch.float16, enabled=amp_enabled):
                    val_out = self.module(x_va_t, r_va_t)
                val_loss = float(self._compute_loss(val_out, yr_va_t, yk_va_t, yv_va_t).item())
            if not math.isfinite(val_loss):
                raise ValueError("Non-finite DELTA-QF validation loss")
            self.history_.append({"epoch": ep + 1, "train_loss": tot_loss / len(x_tr_t), "val_loss": val_loss})
            if val_loss < best_val:
                best_val = val_loss
                best_state = copy.deepcopy(self.module.state_dict())
                stale = 0
            else:
                stale += 1

            if r_dir is not None:
                ckpt_file = r_dir / "epoch_latest.pt"
                tmp_ckpt = r_dir / "epoch_latest.pt.tmp"
                torch.save({
                    "epoch": ep + 1,
                    "model_state": self.module.state_dict(),
                    "best_state": best_state,
                    "optimizer_state": opt.state_dict(),
                    "scheduler_state": sched.state_dict(),
                    "scaler_state": scaler.state_dict(),
                    "history": self.history_,
                    "best_val": best_val,
                    "stale": stale,
                }, tmp_ckpt)
                tmp_ckpt.replace(ckpt_file)
                (r_dir / "resume_manifest.json").write_text(json.dumps({
                    "schema_version": DELTA_QF_VERSION,
                    "config_sha256": cfg_sha,
                    "dataset_sha256": dataset_sha256,
                    "completed_epoch": ep + 1,
                    "best_val_loss": best_val,
                    "stale": stale,
                }, indent=2), encoding="utf-8")

            if stale >= cfg.patience:
                break

        self.module.load_state_dict(best_state)
        self.module.to(torch.device("cpu"))
        self.module.train(False)
        self.best_val_loss_ = best_val
        self._fitted = True
        return self

    def predict(self, X_seq: np.ndarray, reg_vec: np.ndarray) -> dict[str, np.ndarray]:
        """Run deterministic batched inference returning all probabilistic heads."""
        if not self._fitted:
            raise ValueError("DeltaQFForecaster must be fitted before predict")
        x_norm = self._normalize_x(X_seq)
        self.module.train(False)
        with torch.inference_mode():
            out = self.module(
                torch.tensor(x_norm, dtype=torch.float32),
                torch.tensor(reg_vec, dtype=torch.float32),
            )
        return {
            k: v.cpu().numpy()
            for k, v in out.items()
            if k not in ("direction_logits", "tail_logits")
        }

    def save_checkpoint(self, path: str | Path) -> Path:
        """Persist versioned research checkpoint with SHA-256 weight integrity."""
        if not self._fitted or self.feat_mean_ is None or self.feat_std_ is None:
            raise ValueError("Cannot save unfitted DELTA-QF checkpoint")
        out_path = Path(path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        weights = {k: v.cpu() for k, v in self.module.state_dict().items()}
        h = hashlib.sha256()
        for k in sorted(weights):
            h.update(k.encode())
            h.update(weights[k].numpy().tobytes())
        payload = {
            "schema_version": DELTA_QF_VERSION,
            "config": asdict(self.config),
            "feat_mean": self.feat_mean_.tolist(),
            "feat_std": self.feat_std_.tolist(),
            "ret_scale": self.ret_scale_,
            "vol_scale": self.vol_scale_,
            "tail_threshold": self.tail_threshold_,
            "best_val_loss": self.best_val_loss_,
            "weights_sha256": h.hexdigest(),
            "state_dict": weights,
            "execution_eligible": False,
        }
        torch.save(payload, out_path)
        return out_path

    @classmethod
    def load_checkpoint(cls, path: str | Path) -> "DeltaQFForecaster":
        """Restore and integrity-verify a DELTA-QF checkpoint."""
        blob = torch.load(path, map_location="cpu", weights_only=True)
        if blob.get("schema_version") != DELTA_QF_VERSION:
            raise ValueError(f"Unsupported checkpoint schema: {blob.get('schema_version')}")
        cfg = DeltaQFConfig(**blob["config"])
        inst = cls(cfg)
        state = blob["state_dict"]
        h = hashlib.sha256()
        for k in sorted(state):
            h.update(k.encode())
            h.update(state[k].numpy().tobytes())
        if h.hexdigest() != blob.get("weights_sha256"):
            raise ValueError("DELTA-QF checkpoint SHA-256 verification failed")
        inst.module.load_state_dict(state, strict=True)
        inst.feat_mean_ = np.asarray(blob["feat_mean"], dtype=np.float32)
        inst.feat_std_ = np.asarray(blob["feat_std"], dtype=np.float32)
        inst.ret_scale_ = float(blob["ret_scale"])
        inst.vol_scale_ = float(blob["vol_scale"])
        inst.tail_threshold_ = float(blob["tail_threshold"])
        inst.best_val_loss_ = float(blob["best_val_loss"])
        inst.module.train(False)
        inst._fitted = True
        return inst


__all__ = ["DELTA_QF_VERSION", "DeltaQFConfig", "DeltaQFForecaster"]
