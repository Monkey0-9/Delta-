"""DELTA-QF v0: causal temporal + cross-asset neural mixture, research only."""
from __future__ import annotations

import torch
from torch import nn
from torch.nn import functional as F


class CausalBlock(nn.Module):
    def __init__(self, width, dilation):
        super().__init__()
        self.pad = 2 * dilation
        self.conv = nn.Conv1d(width, width, 3, dilation=dilation)
        self.norm = nn.LayerNorm(width)

    def forward(self, x):
        z = self.conv(F.pad(x.transpose(1, 2), (self.pad, 0))).transpose(1, 2)
        return self.norm(x + F.gelu(z))


class DeltaQF(nn.Module):
    """(batch, assets, time, features) -> (batch, assets, horizons).

    Causal convolutions; temporal patches over observed history only; attention
    across assets at same origin; regime-conditioned soft expert mixture.
    No asset embeddings: same parameters across the fixed complete panel.
    """
    def __init__(self, features, horizons, *, width=64, heads=4, layers=2,
                 patch=4, experts=4, regime_dim=7, dropout=.1):
        super().__init__()
        if width % heads or min(features, horizons, layers, patch, experts, regime_dim) < 1:
            raise ValueError("Invalid network dimensions")
        self.patch, self.horizons = patch, horizons
        self.input = nn.Linear(features, width)
        self.tcn = nn.Sequential(*(CausalBlock(width, 2**i) for i in range(layers)))
        self.patch_projection = nn.Linear(width * patch, width)
        self.position = nn.Linear(1, width)
        encoder = nn.TransformerEncoderLayer(width, heads, width*2, dropout,
                                              batch_first=True, norm_first=True)
        self.temporal = nn.TransformerEncoder(encoder, num_layers=layers, enable_nested_tensor=False)
        self.cross = nn.MultiheadAttention(width, heads, dropout=dropout, batch_first=True)
        self.norm = nn.LayerNorm(width)
        self.gate = nn.Sequential(nn.Linear(width+regime_dim, width), nn.GELU(), nn.Linear(width, experts))
        self.experts = nn.ModuleList(nn.Sequential(nn.Linear(width, 2*width), nn.GELU(),
                                                  nn.Dropout(dropout), nn.Linear(2*width, width))
                                     for _ in range(experts))
        self.output = nn.Linear(width, horizons * 5)

    def forward(self, x, regime):
        b, a, t, _ = x.shape
        if t < self.patch or t % self.patch:
            raise ValueError("Lookback must be divisible by patch size")
        z = self.tcn(self.input(x.reshape(b*a, t, -1)))
        p = self.patch_projection(z.reshape(b*a, t//self.patch, -1))
        positions = torch.linspace(-1, 0, p.shape[1], device=p.device, dtype=p.dtype).reshape(1,-1,1)
        p = p + self.position(positions)
        mask = torch.ones(p.shape[1], p.shape[1], dtype=torch.bool, device=p.device).triu(1)
        p = self.temporal(p, mask=mask)[:, -1].reshape(b,a,-1)
        cross, _ = self.cross(p, p, p, need_weights=False)
        z = self.norm(p + cross)
        mix = self.gate(torch.cat([z, regime[:,None,:].expand(-1,a,-1)], dim=-1)).softmax(-1)
        expert = torch.stack([m(z) for m in self.experts], dim=-2)
        raw = self.output(z + (mix.unsqueeze(-1) * expert).sum(-2)).reshape(b,a,self.horizons,5).float()
        center = raw[...,0]
        return {"median": center, "lower": center-F.softplus(raw[...,1]),
                "upper": center+F.softplus(raw[...,2]),
                "direction_logit": raw[...,3], "volatility": F.softplus(raw[...,4]),
                "expert_weights": mix.float()}


def multitask_loss(out, ret, vol, *, rank_weight=.1):
    """Normalized return/volatility targets; proper per-head losses.

    Pairwise rank loss uses only same-origin, same-horizon comparisons.
    Direction ties are excluded rather than labeled negative.
    """
    def pinball(pred, level):
        e = ret - pred
        return torch.maximum(level*e, (level-1)*e).mean()
    quantile = (pinball(out["lower"], .05)+pinball(out["median"], .5)+pinball(out["upper"], .95))/3
    mean_loss = F.smooth_l1_loss(out["median"], ret)
    volatility = F.smooth_l1_loss(out["volatility"], vol)
    mask = ret != 0
    direction = (F.binary_cross_entropy_with_logits(out["direction_logit"], (ret>0).float(), reduction="none") * mask).sum()/mask.sum().clamp(min=1)
    truth = ret[:,:,None,:] - ret[:,None,:,:]
    score = out["median"][:,:,None,:] - out["median"][:,None,:,:]
    ranks = truth != 0
    rank_loss = (F.softplus(-truth.sign()*score)*ranks).sum()/ranks.sum().clamp(min=1)
    return quantile + mean_loss + .3*volatility + .2*direction + rank_weight*rank_loss
