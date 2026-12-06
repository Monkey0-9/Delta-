"""Execution adapters, idempotent client order IDs, reconciliation, and kill-switch handling."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Literal, Protocol

from delta.config import EngineConfig


@dataclass(frozen=True, slots=True)
class OrderIntent:
    symbol: str
    symbol_id: int
    ts_ns: int
    side: Literal["buy", "sell"]
    qty: float


@dataclass(frozen=True, slots=True)
class FillEvent:
    client_order_id: int
    symbol_id: int
    ts_ns: int
    side: Literal["buy", "sell"]
    qty: float
    fill_price: float
    fee: float
    slippage: float


class ClientOrderIdGenerator:
    """Deterministic, collision-resistant u64 idempotent client order ID generator."""

    def __init__(self, session_prefix: str = "delta") -> None:
        self._prefix = session_prefix
        self._seq = 0

    def next_id(self, symbol: str, ts_ns: int, side: str, qty: float) -> int:
        self._seq += 1
        payload = f"{self._prefix}:{self._seq}:{symbol}:{ts_ns}:{side}:{qty:.8f}".encode("utf-8")
        digest = hashlib.blake2b(payload, digest_size=8).digest()
        val = int.from_bytes(digest, "little", signed=False)
        return val if val != 0 else 1


class BrokerAdapter(Protocol):
    def on_market_price(self, symbol_id: int, ts_ns: int, price: float) -> None: ...
    def submit_market_order(self, client_order_id: int, intent: OrderIntent) -> FillEvent | None: ...
    def position_qty(self, symbol_id: int) -> float: ...
    def equity(self) -> float: ...
    def trigger_kill_switch(self, reason: str) -> None: ...
    def is_halted(self) -> bool: ...


class PaperBrokerAdapter:
    """Paper/simulation broker adapter backed directly by the Rust delta_py.Engine."""

    def __init__(self, config: EngineConfig) -> None:
        import delta_py

        self._engine = delta_py.Engine(
            initial_cash=config.initial_cash,
            fee_bps=config.fee_bps,
            slippage_bps=config.slippage_bps,
            max_position_qty=config.risk.max_position_qty,
            max_order_notional=config.risk.max_order_notional,
            max_gross_exposure=config.risk.max_gross_exposure,
            max_drawdown_bps=config.risk.max_drawdown_bps,
        )

    def on_market_price(self, symbol_id: int, ts_ns: int, price: float) -> None:
        self._engine.on_market_price(symbol_id, ts_ns, price)

    def submit_market_order(self, client_order_id: int, intent: OrderIntent) -> FillEvent | None:
        res = self._engine.submit_market_order(
            client_order_id,
            intent.symbol_id,
            intent.ts_ns,
            intent.side,
            intent.qty,
        )
        if res is None:
            return None
        oid, fill_px, fee, slippage = res
        return FillEvent(
            client_order_id=oid,
            symbol_id=intent.symbol_id,
            ts_ns=intent.ts_ns,
            side=intent.side,
            qty=intent.qty,
            fill_price=fill_px,
            fee=fee,
            slippage=slippage,
        )

    def position_qty(self, symbol_id: int) -> float:
        return float(self._engine.position_qty(symbol_id))

    def equity(self) -> float:
        return float(self._engine.equity())

    def cash(self) -> float:
        return float(self._engine.cash())

    def drawdown_bps(self) -> int:
        return int(self._engine.drawdown_bps())

    def trigger_kill_switch(self, reason: str) -> None:
        self._engine.trigger_kill_switch(reason)

    def is_halted(self) -> bool:
        return bool(self._engine.is_halted())


def reconcile_positions(
    oms_positions: dict[int, float],
    broker_positions: dict[int, float],
    ledger_positions: dict[int, float],
    tol: float = 1e-6,
) -> dict[int, tuple[float, float, float]]:
    """Three-way reconciliation (OMS vs Broker vs Ledger). Returns mismatched symbol_ids."""
    all_syms = set(oms_positions) | set(broker_positions) | set(ledger_positions)
    breaks: dict[int, tuple[float, float, float]] = {}
    for sym in sorted(all_syms):
        oms_pos = oms_positions.get(sym, 0.0)
        broker_pos = broker_positions.get(sym, 0.0)
        ledger_pos = ledger_positions.get(sym, 0.0)
        if abs(oms_pos - broker_pos) > tol or abs(broker_pos - ledger_pos) > tol or abs(oms_pos - ledger_pos) > tol:
            breaks[sym] = (oms_pos, broker_pos, ledger_pos)
    return breaks


__all__ = [
    "BrokerAdapter",
    "ClientOrderIdGenerator",
    "FillEvent",
    "OrderIntent",
    "PaperBrokerAdapter",
    "reconcile_positions",
]
