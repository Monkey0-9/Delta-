"""Deterministic replay runner, atomic state journaling, and fail-closed live safety gate."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from delta.config import BrokerSecrets, EngineConfig
from delta.data import ValidatedMarketData
from delta.execution import (
    ClientOrderIdGenerator,
    FillEvent,
    OrderIntent,
    PaperBrokerAdapter,
    reconcile_positions,
)
from delta.strategy import Strategy


@dataclass
class ExecutionJournal:
    """Atomic crash-recovery state journal for positions, seen order IDs, and fills."""

    last_ts_ns: int = 0
    halted: bool = False
    cash: float = 0.0
    positions: dict[int, float] = field(default_factory=dict)
    seen_order_ids: list[int] = field(default_factory=list)
    fills: list[dict] = field(default_factory=list)

    def save_atomic(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        payload = json.dumps(asdict(self), indent=2, sort_keys=True)
        replaced = False
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
            replaced = True
        finally:
            if not replaced:
                tmp.unlink(missing_ok=True)

    @classmethod
    def load(cls, path: Path) -> "ExecutionJournal":
        if not path.exists():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            last_ts_ns=int(raw.get("last_ts_ns", 0)),
            halted=bool(raw.get("halted", False)),
            cash=float(raw.get("cash", 0.0)),
            positions={int(k): float(v) for k, v in raw.get("positions", {}).items()},
            seen_order_ids=[int(x) for x in raw.get("seen_order_ids", [])],
            fills=list(raw.get("fills", [])),
        )


def verify_live_safety_gate(
    config: EngineConfig,
    secrets: BrokerSecrets,
    broker: PaperBrokerAdapter,
    oms_positions: dict[int, float],
    ledger_positions: dict[int, float],
) -> None:
    """Fail-closed pre-live gate: refuses live routing unless secrets, kill-switch, and recon pass."""
    if config.mode != "live":
        raise RuntimeError(f"Live routing refused: engine mode is {config.mode!r}, expected 'live'")
    if not secrets.api_key or not secrets.api_secret:
        raise PermissionError("Live routing refused: missing DELTA_BROKER_API_KEY or DELTA_BROKER_API_SECRET")
    if broker.is_halted():
        raise RuntimeError("Live routing refused: kill switch is active")
    broker_positions = {sym: broker.position_qty(sym) for sym in set(oms_positions) | set(ledger_positions)}
    breaks = reconcile_positions(oms_positions, broker_positions, ledger_positions)
    if breaks:
        raise RuntimeError(f"Live routing refused: 3-way reconciliation breaks detected: {breaks}")


def run_replay(
    market_data: ValidatedMarketData,
    strategy: Strategy,
    config: EngineConfig,
    *,
    symbol: str = "SPY",
    symbol_id: int = 0,
    journal_path: Path | None = None,
    reconcile_every: int = 50,
) -> tuple[PaperBrokerAdapter, ExecutionJournal]:
    """Stream validated historical bars through PaperBrokerAdapter with atomic journaling."""
    broker = PaperBrokerAdapter(config)
    journal = ExecutionJournal.load(journal_path) if journal_path else ExecutionJournal(cash=config.initial_cash)
    if journal.last_ts_ns > 0 and journal.fills:
        for f in journal.fills:
            f_sym_id = int(f["symbol_id"])
            f_ts = int(f["ts_ns"])
            broker.on_market_price(f_sym_id, f_ts, float(f["fill_price"]))
            broker.submit_market_order(
                int(f["client_order_id"]),
                OrderIntent(
                    symbol=symbol,
                    symbol_id=f_sym_id,
                    ts_ns=f_ts,
                    side=f["side"],
                    qty=float(f["qty"]),
                ),
            )
    if journal.halted:
        broker.trigger_kill_switch("resumed from halted journal")
        return broker, journal
    seen_ids = set(journal.seen_order_ids)
    id_gen = ClientOrderIdGenerator(f"replay-{symbol}")
    targets = strategy.generate_target_positions(market_data.closes)
    oms_positions: dict[int, float] = dict(journal.positions)

    for i in range(len(market_data)):
        ts = int(market_data.timestamps_ns[i])
        if ts <= journal.last_ts_ns:
            continue
        px = float(market_data.closes[i])
        broker.on_market_price(symbol_id, ts, px)
        cur_pos = broker.position_qty(symbol_id)
        delta = float(targets[i]) - cur_pos

        if abs(delta) > 1e-8 and not broker.is_halted():
            side = "buy" if delta > 0 else "sell"
            oid = id_gen.next_id(symbol, ts, side, abs(delta))
            if oid not in seen_ids:
                fill: FillEvent | None = broker.submit_market_order(
                    oid,
                    OrderIntent(symbol=symbol, symbol_id=symbol_id, ts_ns=ts, side=side, qty=abs(delta)),
                )
                seen_ids.add(oid)
                journal.seen_order_ids.append(oid)
                if fill is not None:
                    oms_positions[symbol_id] = broker.position_qty(symbol_id)
                    journal.fills.append(asdict(fill))

        journal.last_ts_ns = ts
        journal.cash = broker.cash()
        journal.halted = broker.is_halted()
        journal.positions[symbol_id] = broker.position_qty(symbol_id)

        if reconcile_every > 0 and (i + 1) % reconcile_every == 0:
            breaks = reconcile_positions(
                oms_positions,
                {symbol_id: broker.position_qty(symbol_id)},
                journal.positions,
            )
            if breaks:
                broker.trigger_kill_switch(f"reconciliation break at bar {i}: {breaks}")
                journal.halted = True
                break

    if journal_path is not None:
        journal.save_atomic(journal_path)
    return broker, journal


__all__ = [
    "ExecutionJournal",
    "run_replay",
    "verify_live_safety_gate",
]
