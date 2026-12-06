"""Institutional execution algorithms (TWAP, VWAP, POV, Almgren-Chriss) wired to PaperBrokerAdapter."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

import numpy as np

from delta.execution import ClientOrderIdGenerator, FillEvent, OrderIntent, PaperBrokerAdapter

AlgoStyle = Literal["twap", "vwap", "pov", "almgren_chriss"]


@dataclass(frozen=True, slots=True)
class ChildSlice:
    slice_idx: int
    ts_ns: int
    qty: float


@dataclass(frozen=True, slots=True)
class AlgoExecutionReport:
    style: AlgoStyle
    target_qty: float
    filled_qty: float
    avg_fill_price: float
    arrival_price: float
    implementation_shortfall_bps: float
    total_fees: float
    total_slippage: float
    child_fills: int


def build_algo_schedule(
    *,
    style: AlgoStyle,
    total_qty: float,
    timestamps_ns: np.ndarray,
    expected_volumes: np.ndarray | None = None,
    participation_rate: float = 0.10,
    urgency: float = 0.5,
) -> list[ChildSlice]:
    """Build a deterministic child-order schedule from parent qty and horizon bars."""
    if total_qty <= 0:
        raise ValueError("total_qty must be positive")
    n = int(timestamps_ns.shape[0])
    if n <= 0:
        raise ValueError("timestamps_ns must be non-empty")

    if style == "twap":
        weights = np.ones(n, dtype=np.float64) / n
    elif style == "vwap":
        if expected_volumes is None or expected_volumes.shape[0] != n:
            raise ValueError("vwap requires expected_volumes matching timestamps_ns length")
        vol_sum = float(np.sum(expected_volumes))
        weights = (expected_volumes / vol_sum) if vol_sum > 0 else (np.ones(n, dtype=np.float64) / n)
    elif style == "pov":
        if expected_volumes is None or expected_volumes.shape[0] != n:
            raise ValueError("pov requires expected_volumes matching timestamps_ns length")
        if not (0.0 < participation_rate <= 1.0):
            raise ValueError("participation_rate must be in (0, 1]")
        raw = np.minimum(expected_volumes * participation_rate, total_qty)
        total_cap = float(np.sum(raw))
        if total_cap <= 0:
            weights = np.ones(n, dtype=np.float64) / n
        else:
            # Cap at total_qty; normalize if horizon exceeds parent quantity
            scale = min(1.0, total_qty / total_cap)
            qtys = raw * scale
            return [
                ChildSlice(slice_idx=i, ts_ns=int(timestamps_ns[i]), qty=float(qtys[i]))
                for i in range(n)
                if qtys[i] > 1e-8
            ]
    elif style == "almgren_chriss":
        kappa = max(0.05, urgency)
        t_grid = np.linspace(0.0, 1.0, n + 1, dtype=np.float64)
        traj = np.sinh(kappa * (1.0 - t_grid)) / math.sinh(kappa)
        weights = np.maximum(0.0, traj[:-1] - traj[1:])
        w_sum = float(np.sum(weights))
        weights = weights / w_sum if w_sum > 0 else np.ones(n, dtype=np.float64) / n
    else:
        raise ValueError(f"Unsupported algo style: {style}")

    qtys = total_qty * weights
    return [
        ChildSlice(slice_idx=i, ts_ns=int(timestamps_ns[i]), qty=float(qtys[i]))
        for i in range(n)
        if qtys[i] > 1e-8
    ]


def execute_algo_schedule(
    *,
    broker: PaperBrokerAdapter,
    symbol: str,
    symbol_id: int,
    side: Literal["buy", "sell"],
    style: AlgoStyle,
    total_qty: float,
    timestamps_ns: np.ndarray,
    market_prices: np.ndarray,
    expected_volumes: np.ndarray | None = None,
    participation_rate: float = 0.10,
    urgency: float = 0.5,
) -> AlgoExecutionReport:
    """Execute a child schedule bar-by-bar through PaperBrokerAdapter + RiskGate."""
    if market_prices.shape[0] != timestamps_ns.shape[0]:
        raise ValueError("market_prices and timestamps_ns must have equal length")
    slices = build_algo_schedule(
        style=style,
        total_qty=total_qty,
        timestamps_ns=timestamps_ns,
        expected_volumes=expected_volumes,
        participation_rate=participation_rate,
        urgency=urgency,
    )
    slice_by_ts = {s.ts_ns: s.qty for s in slices}
    id_gen = ClientOrderIdGenerator(f"algo-{style}-{symbol}")
    arrival_px = float(market_prices[0])

    filled_qty = 0.0
    notional_sum = 0.0
    fees = 0.0
    slip = 0.0
    fills: list[FillEvent] = []

    for i in range(timestamps_ns.shape[0]):
        ts = int(timestamps_ns[i])
        px = float(market_prices[i])
        broker.on_market_price(symbol_id, ts, px)
        q = slice_by_ts.get(ts, 0.0)
        if q > 1e-8 and not broker.is_halted():
            oid = id_gen.next_id(symbol, ts, side, q)
            fill = broker.submit_market_order(
                oid,
                OrderIntent(symbol=symbol, symbol_id=symbol_id, ts_ns=ts, side=side, qty=q),
            )
            if fill is not None:
                fills.append(fill)
                filled_qty += fill.qty
                notional_sum += fill.qty * fill.fill_price
                fees += fill.fee
                slip += fill.slippage

    avg_px = (notional_sum / filled_qty) if filled_qty > 0 else arrival_px
    sign = 1.0 if side == "buy" else -1.0
    is_bps = ((avg_px - arrival_px) / arrival_px) * 10_000.0 * sign if arrival_px > 0 else 0.0

    return AlgoExecutionReport(
        style=style,
        target_qty=total_qty,
        filled_qty=filled_qty,
        avg_fill_price=avg_px,
        arrival_price=arrival_px,
        implementation_shortfall_bps=is_bps,
        total_fees=fees,
        total_slippage=slip,
        child_fills=len(fills),
    )


__all__ = [
    "AlgoExecutionReport",
    "AlgoStyle",
    "ChildSlice",
    "build_algo_schedule",
    "execute_algo_schedule",
]
