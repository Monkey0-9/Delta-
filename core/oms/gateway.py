"""Fail-closed OMS gateway: the ONLY sanctioned path from intent to broker.

Architecture (institutional invariant)::

    Strategy / AI proposal
        -> canonical core.domain.Order (validated, idempotent)
        -> risk.firewall.RiskFirewall.check (kill + limits + stale + audit)
        -> broker adapter (paper / Alpaca / IBKR / FIX)
        -> acknowledgement / fill / reconciliation

Never ``AI -> broker``. Any direct broker call that bypasses this gateway
is a P0 safety violation. The gateway:

* resolves the import duality (``core.*`` vs ``delta.core.*``) defensively
* maps the canonical Order to a TradeIntent without float coercion
  (Decimal throughout; shares vs notional never mixed)
* enforces kill-switch board (global/strategy/broker) fail-closed
* enforces idempotency (duplicate key -> BLOCK, no double-submit)
* appends an audit record for every decision (approve AND block)
* is transport-agnostic: brokers are injected as callables/adapters

References (public): FIX 4.4 order lifecycle; Alpaca trading API order
states; standard OMS/EMS separation (order management vs execution).
"""
from __future__ import annotations

import math
import queue
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Callable, Protocol
from uuid import UUID

try:  # repo-root layout
    from core.domain.order import Order, OrderStatus
except ImportError:  # installed-package layout
    from delta.core.domain.order import Order, OrderStatus  # type: ignore

try:
    from risk.firewall.firewall import RiskFirewall
    from risk.pre_trade.validation import RiskVerdict, TradeIntent
except ImportError:  # installed-package layout
    from delta.risk.firewall.firewall import RiskFirewall  # type: ignore
    from delta.risk.pre_trade.validation import RiskVerdict, TradeIntent  # type: ignore


class BrokerSubmit(Protocol):
    def __call__(self, order: Order) -> dict[str, Any]: ...


@dataclass
class GatewayDecision:
    approved: bool
    order: Order
    reasons: tuple[str, ...] = ()
    risk_decision_id: str = ""
    audit_entry: dict[str, Any] = field(default_factory=dict)
    # P0-3: approval and submission are distinct facts. approved=True with
    # submitted=False means risk approval ONLY (order sits at RISK_APPROVED);
    # submitted=True means the broker path ran and the ack was accepted.
    submitted: bool = False


_REJECTED_ACK_STATUSES = frozenset({
    "rejected", "expired", "cancelled", "canceled", "failed",
})
_ACCEPTED_ACK_STATUSES = frozenset({
    "acknowledged", "accepted", "open", "new", "submitted",
    "filled", "partially_filled", "partial", "ok",
})


_NONTERMINAL_RECOVERABLE_STATUSES = (
    OrderStatus.SUBMITTED.value,
    OrderStatus.UNKNOWN.value,
    OrderStatus.ACKNOWLEDGED.value,
    OrderStatus.PARTIALLY_FILLED.value,
    OrderStatus.CANCEL_PENDING.value,
)
_TERMINAL_ORDER_STATUSES = frozenset({
    OrderStatus.FILLED,
    OrderStatus.CANCELLED,
    OrderStatus.REJECTED,
    OrderStatus.EXPIRED,
    OrderStatus.FAILED,
})


def _classify_broker_ack(ack: Any, *, require_order_id: bool = True) -> str:
    """Strictly classify broker acknowledgement into accepted/rejected/unknown.

    DELTA-001 / D-047: Malformed, empty, None, or ambiguous responses—including
    accepted responses lacking an authoritative broker_order_id/order_id—NEVER
    count as accepted; they return ``"unknown"`` so the order enters
    ``OrderStatus.UNKNOWN`` and requires mandatory reconciliation.
    """
    if not isinstance(ack, dict) or not ack:
        return "unknown"
    if ack.get("accepted") is False or ack.get("ack") is False:
        return "rejected"
    if ack.get("rejected") is True:
        return "rejected"

    def _has_order_id() -> bool:
        if not require_order_id:
            return True
        bid = ack.get("broker_order_id") or ack.get("order_id")
        return isinstance(bid, str) and bool(bid.strip())

    status = ack.get("status")
    if isinstance(status, str) and status.strip():
        norm = status.strip().lower()
        if norm in _REJECTED_ACK_STATUSES:
            return "rejected"
        if norm in _ACCEPTED_ACK_STATUSES:
            return "accepted" if _has_order_id() else "unknown"
        return "unknown"
    if ack.get("accepted") is True:
        return "accepted" if _has_order_id() else "unknown"
    ack_val = ack.get("ack")
    if ack_val is True or (isinstance(ack_val, str) and ack_val.strip().lower() in _ACCEPTED_ACK_STATUSES):
        return "accepted" if _has_order_id() else "unknown"
    return "unknown"


@dataclass
class OrderGateway:
    """Single fail-closed order path. Fail closed over fail open."""

    firewall: RiskFirewall
    audit_log: list[dict[str, Any]] = field(default_factory=list)
    # P0-4: production gateways require a verified role on every mutating
    # order call. require_role=False is an explicit non-production escape
    # hatch (perf harnesses, drills); it warns loudly and stamps the audit
    # trail. There is no silent legacy path.
    require_role: bool = True
    persist_path: str | Path | None = None
    _pending_reconciliation: dict[str, Order] = field(default_factory=dict, repr=False)
    _submission_intents: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    _reserved_by_key: dict[str, Decimal] = field(default_factory=dict, repr=False)
    _open_orders: dict[str, Order] = field(default_factory=dict, repr=False)
    _state_versions: dict[str, int] = field(default_factory=dict, repr=False)
    last_reconcile_metrics: dict[str, Any] = field(default_factory=dict, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _lookup_slots: threading.BoundedSemaphore = field(default_factory=lambda: threading.BoundedSemaphore(4), repr=False)

    def __post_init__(self) -> None:
        if self.persist_path is not None:
            self._init_store()
            self._load_pending()

    def _connect_store(self) -> sqlite3.Connection:
        p = Path(self.persist_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def _init_store(self) -> None:
        with self._connect_store() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS oms_gateway_intents (
                    idempotency_key TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    instrument_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    time_in_force TEXT NOT NULL,
                    limit_price TEXT,
                    stop_price TEXT,
                    status TEXT NOT NULL,
                    reserved_notional TEXT NOT NULL,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    intent_json TEXT NOT NULL,
                    updated_ts TEXT NOT NULL
                )
                """
            )
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(oms_gateway_intents)").fetchall()
            }
            if "state_version" not in cols:
                conn.execute(
                    "ALTER TABLE oms_gateway_intents ADD COLUMN state_version INTEGER NOT NULL DEFAULT 1"
                )

    def _load_pending(self) -> None:
        from core.domain.order import OrderSide, OrderType, TimeInForce
        placeholders = ",".join("?" for _ in _NONTERMINAL_RECOVERABLE_STATUSES)
        with self._connect_store() as conn:
            rows = conn.execute(
                f"SELECT * FROM oms_gateway_intents WHERE status IN ({placeholders})",  # nosec B608 -- only '?' placeholders interpolated; all values bound
                _NONTERMINAL_RECOVERABLE_STATUSES,
            ).fetchall()
        for row in rows:
            key = str(row["idempotency_key"])
            st = OrderStatus(str(row["status"]))
            o = Order(
                instrument_id=UUID(str(row["instrument_id"])),
                side=OrderSide(str(row["side"])),
                quantity=Decimal(str(row["quantity"])),
                order_type=OrderType(str(row["order_type"])),
                time_in_force=TimeInForce(str(row["time_in_force"])),
                limit_price=Decimal(str(row["limit_price"])) if row["limit_price"] else None,
                stop_price=Decimal(str(row["stop_price"])) if row["stop_price"] else None,
                order_id=UUID(str(row["order_id"])),
                idempotency_key=key,
                status=st,
                filled_quantity=Decimal(str(json.loads(str(row["intent_json"])).get("filled_quantity", "0"))),
            )
            self._submission_intents[key] = json.loads(str(row["intent_json"]))
            self._state_versions[key] = int(row["state_version"]) if "state_version" in row.keys() else 1
            if st in (OrderStatus.SUBMITTED, OrderStatus.UNKNOWN):
                self._pending_reconciliation[key] = o
            else:
                self._open_orders[key] = o
            res = Decimal(str(row["reserved_notional"]))
            if res > 0:
                self._reserved_by_key[key] = res

    def _save_intent(
        self,
        order: Order,
        intent_meta: dict[str, Any],
        reserved: Decimal,
        ts: datetime,
        *,
        expected_version: int | None = None,
        reservation_ceiling: Decimal | None = None,
        claim_new: bool = False,
        current_position: Decimal | None = None,
        max_intraday_position: Decimal | None = None,
    ) -> int:
        next_ver = self._state_versions.get(order.idempotency_key, 0) + 1
        if expected_version is not None and self._state_versions.get(order.idempotency_key, 0) != expected_version:
            raise ValueError(
                f"state_version conflict for {order.idempotency_key!r}: "
                f"expected={expected_version}, current={self._state_versions.get(order.idempotency_key, 0)}"
            )
        if self.persist_path is not None:
            with self._connect_store() as conn:
                # Serialize the durable version check and write across gateway instances.
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT state_version FROM oms_gateway_intents WHERE idempotency_key = ?",
                    (order.idempotency_key,),
                ).fetchone()
                if claim_new and row is not None:
                    raise ValueError("durable_duplicate_idempotency_key")
                if reservation_ceiling is not None:
                    amounts = conn.execute(
                        "SELECT reserved_notional FROM oms_gateway_intents WHERE idempotency_key != ?",
                        (order.idempotency_key,),
                    ).fetchall()
                    total = sum((Decimal(r["reserved_notional"]) for r in amounts), Decimal("0"))
                    if not total.is_finite() or total < 0 or total + reserved > reservation_ceiling:
                        raise ValueError("shared_reservation_limit_breach")
                if current_position is not None and max_intraday_position is not None:
                    placeholders = ",".join("?" for _ in _NONTERMINAL_RECOVERABLE_STATUSES)
                    inst_rows = conn.execute(
                        f"SELECT side, quantity, intent_json FROM oms_gateway_intents "  # nosec B608 -- only '?' placeholders interpolated; all values bound
                        f"WHERE instrument_id = ? AND idempotency_key != ? AND status IN ({placeholders})",
                        (str(order.instrument_id), order.idempotency_key, *_NONTERMINAL_RECOVERABLE_STATUSES),
                    ).fetchall()
                    open_signed = Decimal("0")
                    for ir in inst_rows:
                        iqty = Decimal(str(ir["quantity"]))
                        ifilled = Decimal(str(json.loads(str(ir["intent_json"])).get("filled_quantity", "0")))
                        irem = max(Decimal("0"), iqty - ifilled)
                        open_signed += irem if str(ir["side"]).lower() == "buy" else -irem
                    signed = order.quantity if order.side.value == "buy" else -order.quantity
                    if abs(current_position + open_signed + signed) > max_intraday_position:
                        raise ValueError("shared_position_limit_breach")
                durable_version = int(row["state_version"]) if row is not None else 0
                if durable_version != next_ver - 1:
                    raise ValueError(
                        f"state_version conflict for {order.idempotency_key!r}: "
                        f"expected={next_ver - 1}, durable={durable_version}"
                    )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO oms_gateway_intents (
                        idempotency_key, order_id, instrument_id, side, quantity,
                        order_type, time_in_force, limit_price, stop_price,
                        status, reserved_notional, state_version, intent_json, updated_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order.idempotency_key,
                        str(order.order_id),
                        str(order.instrument_id),
                        order.side.value,
                        str(order.quantity),
                        order.order_type.value,
                        order.time_in_force.value,
                        str(order.limit_price) if order.limit_price is not None else None,
                        str(order.stop_price) if order.stop_price is not None else None,
                        order.status.value,
                        str(reserved),
                        next_ver,
                        json.dumps(intent_meta, sort_keys=True),
                        ts.isoformat(),
                    ),
                )
        self._state_versions[order.idempotency_key] = next_ver
        return next_ver

    @property
    def reserved_notional(self) -> Decimal:
        with self._lock:
            return sum(self._reserved_by_key.values(), Decimal("0"))

    def reconcile(
        self,
        idempotency_key: str,
        resolved_status: OrderStatus,
        *,
        broker_order_id: str | None = None,
        filled_quantity: Decimal | None = None,
        now: datetime | None = None,
    ) -> Order:
        """Resolve a pending SUBMITTED/UNKNOWN (or open) order with durable-first commit."""
        with self._lock:
            if idempotency_key in self._pending_reconciliation:
                pending = self._pending_reconciliation[idempotency_key]
            elif idempotency_key in self._open_orders:
                pending = self._open_orders[idempotency_key]
            else:
                raise KeyError(f"no pending or open order for idempotency_key={idempotency_key!r}")
            ts = now or datetime.now(timezone.utc)
            # Reconciliation observes authoritative broker state, including events
            # missed during a crash. Ordinary Order.transition remains strict.
            if resolved_status == pending.status:
                resolved = replace(pending, updated_at=ts)
            elif pending.status == OrderStatus.SUBMITTED and resolved_status in (
                OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED, OrderStatus.CANCELLED, OrderStatus.EXPIRED
            ):
                resolved = pending.transition(OrderStatus.UNKNOWN, timestamp=ts).transition(resolved_status, timestamp=ts)
            elif pending.status in (OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED) and resolved_status == OrderStatus.CANCELLED:
                resolved = pending.transition(OrderStatus.CANCEL_PENDING, timestamp=ts).transition(resolved_status, timestamp=ts)
            else:
                resolved = pending.transition(resolved_status, timestamp=ts)
            meta = dict(self._submission_intents.get(idempotency_key, {}))
            if filled_quantity is not None:
                if not filled_quantity.is_finite() or filled_quantity < 0:
                    raise ValueError(f"invalid negative or non-finite filled_quantity: {filled_quantity}")
                if filled_quantity > pending.quantity:
                    raise ValueError(
                        f"excessive filled_quantity {filled_quantity} > order quantity {pending.quantity}"
                    )
                prev_filled = Decimal(str(meta.get("filled_quantity", "0")))
                if filled_quantity < prev_filled:
                    raise ValueError(
                        f"decreasing cumulative filled_quantity {filled_quantity} < previous {prev_filled}"
                    )
                meta["filled_quantity"] = str(filled_quantity)
            if resolved_status == OrderStatus.FILLED:
                if filled_quantity is not None and filled_quantity != pending.quantity:
                    raise ValueError("FILLED requires full cumulative quantity")
                filled_quantity = pending.quantity
                meta["filled_quantity"] = str(filled_quantity)
            if filled_quantity is not None:
                resolved = replace(resolved, filled_quantity=filled_quantity)
            meta["resolved_status"] = resolved_status.value
            meta["resolved_ts"] = ts.isoformat()
            if broker_order_id:
                meta["broker_order_id"] = broker_order_id

            # D-037: Maintain reservation for non-terminal orders (adjusting for partial fills).
            if resolved_status in _TERMINAL_ORDER_STATUSES:
                new_reserved = Decimal("0")
            elif filled_quantity is not None and "ref_price" in meta:
                rem_qty = max(Decimal("0"), pending.quantity - filled_quantity)
                new_reserved = rem_qty * Decimal(str(meta["ref_price"]))
            else:
                new_reserved = self._reserved_by_key.get(idempotency_key, Decimal("0"))

            # D-039: Persist durably BEFORE mutating in-memory state.
            self._save_intent(resolved, meta, new_reserved, ts)

            self._submission_intents[idempotency_key] = meta
            self._pending_reconciliation.pop(idempotency_key, None)
            if resolved_status in _TERMINAL_ORDER_STATUSES or new_reserved <= 0:
                self._reserved_by_key.pop(idempotency_key, None)
            else:
                self._reserved_by_key[idempotency_key] = new_reserved
            if resolved_status in _TERMINAL_ORDER_STATUSES:
                self._open_orders.pop(idempotency_key, None)
            else:
                self._open_orders[idempotency_key] = resolved
            self.audit_log.append({
                "ts": ts.isoformat(),
                "order_id": str(resolved.order_id),
                "idempotency_key": idempotency_key,
                "verdict": "reconciled",
                "resolved_status": resolved_status.value,
                "broker_order_id": broker_order_id,
            })
            return resolved

    def settle_order(
        self,
        idempotency_key: str,
        final_status: OrderStatus = OrderStatus.FILLED,
        *,
        filled_quantity: Decimal | None = None,
        now: datetime | None = None,
    ) -> Order:
        """Update or settle an open order (e.g., partial fill or terminal fill/cancel)."""
        return self.reconcile(
            idempotency_key, final_status, filled_quantity=filled_quantity, now=now
        )

    def reconcile_open_orders(
        self,
        lookup_fn: Callable[[str, UUID], OrderStatus | str | tuple[OrderStatus | str, str | None] | None],
        *,
        now: datetime | None = None,
        timeout_s: float = 5.0,
        max_workers: int = 4,
    ) -> dict[str, Order]:
        """D-038/D-040/D-048/D-055/D-056: Snapshot all nonterminal orders with monotonic
        version, run bounded broker I/O outside lock, isolate failures, and commit."""
        with self._lock:
            combined = list(self._pending_reconciliation.items()) + list(self._open_orders.items())
            snapshot = [
                (key, order.order_id, self._state_versions.get(key, 0))
                for key, order in combined
            ]

        outcomes: list[tuple[str, int, Any]] = []
        errors: dict[str, str] = {}
        if not math.isfinite(timeout_s) or timeout_s <= 0 or not isinstance(max_workers, int) or max_workers <= 0:
            raise ValueError("positive finite timeout_s and positive integer max_workers required")
        # Fixed per-gateway capacity persists across calls. A hung adapter consumes
        # a slot until it returns; repeated calls cannot leak unbounded workers.
        # Daemon workers never commit results themselves, so late responses are ignored.
        completed = queue.Queue()
        deadline = time.monotonic() + timeout_s
        active = 0
        pending = iter(snapshot)
        workers = min(max_workers, 4)
        def lookup(key, oid, version):
            try:
                completed.put((key, version, lookup_fn(key, oid), None))
            except Exception as exc:
                completed.put((key, version, None, f"lookup_error: {exc}"))
            finally:
                self._lookup_slots.release()
        exhausted = False
        while not exhausted or active:
            while active < workers and not exhausted:
                try:
                    key, oid, version = next(pending)
                except StopIteration:
                    exhausted = True
                    break
                if not self._lookup_slots.acquire(blocking=False):
                    errors[key] = "lookup_capacity_exhausted"
                    continue
                try:
                    threading.Thread(target=lookup, args=(key, oid, version), daemon=True,
                                     name="oms-reconcile").start()
                    active += 1
                except Exception:
                    self._lookup_slots.release()
                    raise
            remaining = deadline - time.monotonic()
            if not active or remaining <= 0:
                break
            try:
                key, version, result, error = completed.get(timeout=remaining)
            except queue.Empty:
                break
            active -= 1
            if error:
                errors[key] = error
            else:
                outcomes.append((key, version, result))
        accounted = {key for key, _, _ in outcomes} | errors.keys()
        for key, _, _ in snapshot:
            if key not in accounted:
                errors[key] = f"lookup_timeout: exceeded {timeout_s}s"

        resolved_map: dict[str, Order] = {}
        with self._lock:
            for key, snap_ver, res in outcomes:
                if res is None:
                    continue
                current = self._pending_reconciliation.get(key) or self._open_orders.get(key)
                if current is None or self._state_versions.get(key, 0) != snap_ver:
                    errors[key] = "version_mismatch: order state_version changed during reconciliation"
                    continue
                try:
                    if isinstance(res, tuple):
                        raw_status, broker_order_id = res
                    else:
                        raw_status, broker_order_id = res, None
                    target_status = (
                        raw_status
                        if isinstance(raw_status, OrderStatus)
                        else OrderStatus(str(raw_status).lower())
                    )
                    resolved_map[key] = self.reconcile(
                        key, target_status, broker_order_id=broker_order_id, now=now
                    )
                except Exception as exc:
                    errors[key] = f"transition_error: {exc}"
            self.last_reconcile_metrics = {
                "attempted": len(snapshot),
                "resolved": len(resolved_map),
                "failed": len(errors),
                "errors": errors,
            }
        return resolved_map

    def submit(
        self,
        order: Order,
        *,
        ref_price: Decimal | None = None,
        current_position: Decimal | None = None,
        data_age_s: float | None = None,
        authorized: bool = False,
        price_source: str | None = None,
        broker: BrokerSubmit | None = None,
        now: datetime | None = None,
        actor: str | None = None,
        role: Any | None = None,
        portfolio_gross: Decimal | None = None,
        portfolio_equity: Decimal | None = None,
    ) -> GatewayDecision:
        with self._lock:
            return self._submit_unlocked(
                order,
                ref_price=ref_price,
                current_position=current_position,
                data_age_s=data_age_s,
                authorized=authorized,
                price_source=price_source,
                broker=broker,
                now=now,
                actor=actor,
                role=role,
                portfolio_gross=portfolio_gross,
                portfolio_equity=portfolio_equity,
            )

    def _submit_unlocked(
        self,
        order: Order,
        *,
        ref_price: Decimal | None = None,
        current_position: Decimal | None = None,
        data_age_s: float | None = None,
        authorized: bool = False,
        price_source: str | None = None,
        broker: BrokerSubmit | None = None,
        now: datetime | None = None,
        actor: str | None = None,
        role: Any | None = None,
        portfolio_gross: Decimal | None = None,
        portfolio_equity: Decimal | None = None,
    ) -> GatewayDecision:
        ts = now or datetime.now(timezone.utc)
        # P0-4: missing role on the production path is a refusal, not a
        # warning. The legacy warn-and-route branch survives ONLY behind
        # explicit require_role=False (non-production). Scrubbing still
        # applies on every path so a pasted token never lands at rest.
        import os as _os

        _secret = _os.environ.get("DELTA_UNLOCK_TOKEN", "") or None

        def _scrub(text: object) -> object:
            if _secret and isinstance(text, str) and _secret in text:
                return text.replace(_secret, "[REDACTED]")
            return text

        _legacy = role is None and not self.require_role
        if role is None and self.require_role:
            entry = {
                "ts": ts.isoformat(),
                "order_id": str(order.order_id),
                "idempotency_key": order.idempotency_key,
                "verdict": "block",
                "reasons": ["missing_role:role_required"],
                "risk_decision_id": "",
                "broker_ack": None,
                "submitted": False,
                "actor": _scrub(actor),
            }
            self.audit_log.append(entry)
            return GatewayDecision(False, order, ("missing_role:role_required",),
                                   "", entry, submitted=False)
        if _legacy:
            import warnings as _warnings

            _warnings.warn(
                "gateway.submit() without role= is legacy (require_role=False) "
                "and must never be used on the production execution path.",
                FutureWarning, stacklevel=2)

        # RBAC gate (optional: None preserves legacy behavior for existing
        # callers). Order routing requires RISK_OFFICER+; unknown or
        # under-privileged roles are refused with a reason and audit-logged
        # before the firewall ever sees the order.
        if role is not None:
            try:
                from security.authorization import Permission, normalize_role, role_can
            except ImportError:  # fail closed when the RBAC module is missing
                entry = {
                    "ts": ts.isoformat(),
                    "order_id": str(order.order_id),
                    "idempotency_key": order.idempotency_key,
                    "verdict": "block",
                    "reasons": ["unauthorized_role:rbac_unavailable"],
                    "risk_decision_id": "",
                    "broker_ack": None,
                    "actor": _scrub(actor),
                }
                self.audit_log.append(entry)
                return GatewayDecision(False, order, ("unauthorized_role:rbac_unavailable",),
                                       "", entry)
            resolved = normalize_role(role)
            if resolved is None or not role_can(resolved, Permission.SUBMIT_ORDER):
                _role = _scrub(str(role))
                reason = f"unauthorized_role:{_role}"
                entry = {
                    "ts": ts.isoformat(),
                    "order_id": str(order.order_id),
                    "idempotency_key": order.idempotency_key,
                    "verdict": "block",
                    "reasons": [reason],
                    "risk_decision_id": "",
                    "broker_ack": None,
                    "actor": _scrub(actor),
                    "role": _role,
                }
                self.audit_log.append(entry)
                return GatewayDecision(False, order, (reason,), "", entry)
        if order.idempotency_key in self._pending_reconciliation:
            entry = {
                "ts": ts.isoformat(),
                "order_id": str(order.order_id),
                "idempotency_key": order.idempotency_key,
                "verdict": "block",
                "reasons": ["idempotency_reconciliation_required"],
                "risk_decision_id": "",
                "broker_ack": None,
                "submitted": False,
                "reconciliation_required": True,
                "actor": _scrub(actor),
            }
            self.audit_log.append(entry)
            return GatewayDecision(
                False,
                self._pending_reconciliation[order.idempotency_key],
                ("idempotency_reconciliation_required",),
                "",
                entry,
                submitted=False,
            )

        intent = TradeIntent(
            order_id=order.order_id,
            instrument_id=order.instrument_id,
            side=order.side.value,
            quantity=order.quantity,
            limit_price=order.limit_price,
            idempotency_key=order.idempotency_key,
            authorized=authorized,
            price_source=price_source if isinstance(price_source, str) else "",
        )
        effective_gross = (
            portfolio_gross + self.reserved_notional
            if portfolio_gross is not None
            else None
        )
        decision = self.firewall.check(
            intent,
            ref_price=ref_price,
            current_position=current_position,
            data_age_s=data_age_s,
            now=ts,
            portfolio_gross=effective_gross,
            portfolio_equity=portfolio_equity,
        )
        entry: dict[str, Any] = {
            "ts": ts.isoformat(),
            "order_id": str(order.order_id),
            "idempotency_key": order.idempotency_key,
            "verdict": decision.verdict.value,
            "reasons": list(decision.reasons),
            "risk_decision_id": decision.risk_decision_id,
            "legacy_bypass": _legacy,
            "submitted": False,
        }
        if decision.verdict != RiskVerdict.APPROVE:
            entry["broker_ack"] = None
            self.audit_log.append(entry)
            return GatewayDecision(
                approved=False,
                order=order,
                reasons=decision.reasons,
                risk_decision_id=decision.risk_decision_id,
                audit_entry=entry,
            )
        # Approved: advance lifecycle CREATED -> VALIDATED -> RISK_APPROVED
        # -> SUBMITTED. Any broker exception -> SUBMITTED -> FAILED (both are
        # legal transitions; returning a RISK_APPROVED object for a failed
        # submit is a state lie and is forbidden).
        try:
            o1 = order.transition(OrderStatus.VALIDATED, timestamp=ts)
            o2 = o1.transition(OrderStatus.RISK_APPROVED, timestamp=ts)
        except ValueError as exc:
            entry["broker_ack"] = None
            entry["lifecycle_error"] = str(exc)
            self.audit_log.append(entry)
            return GatewayDecision(False, order, ("lifecycle_transition_failed",),
                                   decision.risk_decision_id, entry)
        ack: dict[str, Any] | None = None
        if broker is not None:
            try:
                submitted = o2.transition(OrderStatus.SUBMITTED, timestamp=ts)
            except ValueError as exc:
                entry["broker_ack"] = None
                entry["lifecycle_error"] = str(exc)
                self.audit_log.append(entry)
                return GatewayDecision(False, o2, ("lifecycle_transition_failed",),
                                       decision.risk_decision_id, entry)
            intent_meta = {
                "order_id": str(submitted.order_id),
                "instrument_id": str(submitted.instrument_id),
                "side": submitted.side.value,
                "quantity": str(submitted.quantity),
                "ref_price": str(ref_price) if ref_price is not None else "0",
                "submitted_ts": ts.isoformat(),
                "risk_decision_id": decision.risk_decision_id,
            }
            if current_position is not None:
                signed_qty = submitted.quantity if submitted.side.value == "buy" else -submitted.quantity
                exposure_delta_qty = max(Decimal("0"), abs(current_position + signed_qty) - abs(current_position))
            else:
                exposure_delta_qty = submitted.quantity
            reserve_amt = (
                exposure_delta_qty * ref_price
                if ref_price is not None and ref_price > 0
                else Decimal("0")
            )
            # D-039: Persist SUBMITTED intent BEFORE broker call & in-memory commit
            ceiling = self.firewall.limits.max_gross_exposure
            if portfolio_equity is not None:
                ceiling = min(ceiling, portfolio_equity * self.firewall.limits.max_leverage)
            ceiling -= portfolio_gross if portfolio_gross is not None else Decimal("0")
            try:
                self._save_intent(
                    submitted,
                    intent_meta,
                    reserve_amt,
                    ts,
                    reservation_ceiling=ceiling,
                    claim_new=True,
                    current_position=current_position,
                    max_intraday_position=self.firewall.limits.max_intraday_position,
                )
            except ValueError as exc:
                if str(exc) not in (
                    "durable_duplicate_idempotency_key",
                    "shared_reservation_limit_breach",
                    "shared_position_limit_breach",
                ):
                    raise
                if str(exc) in ("shared_reservation_limit_breach", "shared_position_limit_breach"):
                    self.firewall._seen_keys.discard(order.idempotency_key)
                entry.update(verdict="block", reasons=[str(exc)], broker_ack=None)
                self.audit_log.append(entry)
                return GatewayDecision(False, o2, (str(exc),), decision.risk_decision_id, entry)

            self._submission_intents[order.idempotency_key] = intent_meta
            if reserve_amt > 0:
                self._reserved_by_key[order.idempotency_key] = reserve_amt
            try:
                ack = broker(submitted)
            except Exception as exc:  # fail closed: ambiguous unless confirmed rejected
                if getattr(exc, "confirmed_rejected", False):
                    failed = submitted.transition(OrderStatus.FAILED, timestamp=ts)
                    self._save_intent(failed, intent_meta, Decimal("0"), ts)
                    self._reserved_by_key.pop(order.idempotency_key, None)
                    entry["broker_ack"] = {"error": str(exc), "confirmed_rejected": True}
                    self.audit_log.append(entry)
                    return GatewayDecision(False, failed, ("broker_submit_failed",),
                                           decision.risk_decision_id, entry,
                                           submitted=False)
                unknown = submitted.transition(OrderStatus.UNKNOWN, timestamp=ts)
                self._save_intent(unknown, intent_meta, reserve_amt, ts)
                self._pending_reconciliation[order.idempotency_key] = unknown
                entry["broker_ack"] = {"error": str(exc)}
                entry["submitted"] = True
                entry["reconciliation_required"] = True
                self.audit_log.append(entry)
                return GatewayDecision(False, unknown, ("broker_outcome_unknown",),
                                       decision.risk_decision_id, entry,
                                       submitted=True)
            ack_class = _classify_broker_ack(ack)
            if ack_class == "rejected":
                rejected = submitted.transition(OrderStatus.REJECTED, timestamp=ts)
                self._save_intent(rejected, intent_meta, Decimal("0"), ts)
                self._reserved_by_key.pop(order.idempotency_key, None)
                entry["broker_ack"] = ack
                self.audit_log.append(entry)
                return GatewayDecision(False, rejected, ("broker_rejected",),
                                       decision.risk_decision_id, entry,
                                       submitted=False)
            if ack_class == "unknown":
                unknown = submitted.transition(OrderStatus.UNKNOWN, timestamp=ts)
                self._save_intent(unknown, intent_meta, reserve_amt, ts)
                self._pending_reconciliation[order.idempotency_key] = unknown
                entry["broker_ack"] = ack
                entry["submitted"] = True
                entry["reconciliation_required"] = True
                self.audit_log.append(entry)
                return GatewayDecision(False, unknown, ("broker_ack_ambiguous",),
                                       decision.risk_decision_id, entry,
                                       submitted=True)
            acked = submitted.transition(OrderStatus.ACKNOWLEDGED, timestamp=ts)
            # D-037/D-049: If ack is immediately FILLED or PARTIALLY_FILLED, record
            # authoritative fill quantity before releasing/adjusting reservation.
            ack_status_str = str(ack.get("status", "")).strip().lower()
            raw_filled = ack.get("filled_qty", ack.get("filled"))
            if ack_status_str in ("filled", "partially_filled", "partial"):
                malformed_fill = False
                fill_amt = Decimal("0")
                if raw_filled is not None and str(raw_filled).strip() != "":
                    try:
                        fill_amt = Decimal(str(raw_filled))
                    except (InvalidOperation, ValueError, TypeError):
                        malformed_fill = True
                elif ack_status_str == "filled":
                    fill_amt = acked.remaining_quantity
                else:
                    malformed_fill = True

                if (
                    malformed_fill
                    or not fill_amt.is_finite()
                    or fill_amt <= Decimal("0")
                    or fill_amt > acked.remaining_quantity
                ):
                    unknown = submitted.transition(OrderStatus.UNKNOWN, timestamp=ts)
                    self._save_intent(unknown, intent_meta, reserve_amt, ts)
                    self._pending_reconciliation[order.idempotency_key] = unknown
                    entry["broker_ack"] = ack
                    entry["submitted"] = True
                    entry["reconciliation_required"] = True
                    entry["reasons"] = ["broker_ack_malformed_fill"]
                    self.audit_log.append(entry)
                    return GatewayDecision(
                        False,
                        unknown,
                        ("broker_ack_malformed_fill",),
                        decision.risk_decision_id,
                        entry,
                        submitted=True,
                    )

                filled_order = acked.record_fill(fill_amt, timestamp=ts)
                intent_meta["filled_quantity"] = str(filled_order.filled_quantity)
                if filled_order.status == OrderStatus.FILLED:
                    new_res = Decimal("0")
                elif ref_price is not None and ref_price > 0:
                    new_res = max(Decimal("0"), filled_order.remaining_quantity) * ref_price
                else:
                    new_res = reserve_amt
                self._save_intent(filled_order, intent_meta, new_res, ts)
                if new_res <= 0:
                    self._reserved_by_key.pop(order.idempotency_key, None)
                else:
                    self._reserved_by_key[order.idempotency_key] = new_res
                    self._open_orders[order.idempotency_key] = filled_order
                entry["broker_ack"] = ack
                entry["submitted"] = True
                self.audit_log.append(entry)
                return GatewayDecision(True, filled_order, (), decision.risk_decision_id,
                                       entry, submitted=True)
            self._save_intent(acked, intent_meta, reserve_amt, ts)
            self._open_orders[order.idempotency_key] = acked
            entry["broker_ack"] = ack
            entry["submitted"] = True
            self.audit_log.append(entry)
            return GatewayDecision(True, acked, (), decision.risk_decision_id,
                                   entry, submitted=True)
        entry["broker_ack"] = ack
        self.audit_log.append(entry)
        return GatewayDecision(True, o2, (), decision.risk_decision_id, entry,
                               submitted=False)


def canonical_to_legacy_kwargs(
    order: Order,
    *,
    symbol: str,
    tick_size: Decimal | None = None,
) -> dict[str, Any]:
    """Explicit canonical (Decimal/UUID) -> legacy broker-ticket mapping.

    Rejects silently-unsafe coercion: fractional share quantities and
    non-positive prices raise instead of truncating. Preserves fixed-point
    decimal string prices (DELTA-004) and validates optional tick_size.
    """
    qty = order.quantity
    if qty != qty.to_integral_value():
        raise ValueError(f"fractional share quantity cannot map to broker ticket: {qty}")
    if qty <= 0:
        raise ValueError(f"non-positive quantity: {qty}")
    if tick_size is not None and tick_size <= 0:
        raise ValueError(f"non-positive tick_size: {tick_size}")
    kw: dict[str, Any] = {
        "symbol": symbol,
        "side": order.side.value,
        "order_type": order.order_type.value,
        "quantity": int(qty),
        "time_in_force": order.time_in_force.value,
    }
    if order.limit_price is not None:
        if order.limit_price <= 0:
            raise ValueError(f"non-positive limit price: {order.limit_price}")
        if tick_size is not None and (order.limit_price % tick_size) != 0:
            raise ValueError(
                f"limit price {order.limit_price} is not aligned to tick_size {tick_size}"
            )
        kw["price"] = str(order.limit_price)
    if order.stop_price is not None:
        if order.stop_price <= 0:
            raise ValueError(f"non-positive stop price: {order.stop_price}")
        if tick_size is not None and (order.stop_price % tick_size) != 0:
            raise ValueError(
                f"stop price {order.stop_price} is not aligned to tick_size {tick_size}"
            )
        kw["stop_price"] = str(order.stop_price)
    return kw


def _next(order: Order) -> frozenset:  # minimal helper for transition reachability
    try:
        from core.domain.order import _ALLOWED_TRANSITIONS as _T
    except ImportError:
        from delta.core.domain.order import _ALLOWED_TRANSITIONS as _T  # type: ignore
    return _T.get(order.status, frozenset())


__all__ = ["OrderGateway", "GatewayDecision", "BrokerSubmit", "canonical_to_legacy_kwargs"]
