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

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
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


def _classify_broker_ack(ack: Any) -> str:
    """Strictly classify broker acknowledgement into accepted/rejected/unknown.

    DELTA-001: Malformed, empty, None, or ambiguous responses NEVER count as
    accepted; they return ``"unknown"`` so the order enters ``OrderStatus.UNKNOWN``
    and requires mandatory reconciliation.
    """
    if not isinstance(ack, dict) or not ack:
        return "unknown"
    if ack.get("accepted") is False or ack.get("ack") is False:
        return "rejected"
    if ack.get("rejected") is True:
        return "rejected"
    status = ack.get("status")
    if isinstance(status, str) and status.strip():
        norm = status.strip().lower()
        if norm in _REJECTED_ACK_STATUSES:
            return "rejected"
        if norm in _ACCEPTED_ACK_STATUSES:
            return "accepted"
        return "unknown"
    if ack.get("accepted") is True:
        return "accepted"
    ack_val = ack.get("ack")
    if ack_val is True or (isinstance(ack_val, str) and ack_val.strip().lower() in _ACCEPTED_ACK_STATUSES):
        return "accepted"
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
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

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
                    intent_json TEXT NOT NULL,
                    updated_ts TEXT NOT NULL
                )
                """
            )

    def _load_pending(self) -> None:
        from core.domain.order import OrderSide, OrderType, TimeInForce
        with self._connect_store() as conn:
            rows = conn.execute(
                "SELECT * FROM oms_gateway_intents WHERE status = ?",
                (OrderStatus.UNKNOWN.value,),
            ).fetchall()
        for row in rows:
            key = str(row["idempotency_key"])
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
                status=OrderStatus.UNKNOWN,
            )
            self._pending_reconciliation[key] = o
            self._submission_intents[key] = json.loads(str(row["intent_json"]))
            res = Decimal(str(row["reserved_notional"]))
            if res > 0:
                self._reserved_by_key[key] = res

    def _save_intent(self, order: Order, intent_meta: dict[str, Any], reserved: Decimal, ts: datetime) -> None:
        if self.persist_path is None:
            return
        with self._connect_store() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO oms_gateway_intents (
                    idempotency_key, order_id, instrument_id, side, quantity,
                    order_type, time_in_force, limit_price, stop_price,
                    status, reserved_notional, intent_json, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    json.dumps(intent_meta, sort_keys=True),
                    ts.isoformat(),
                ),
            )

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
        now: datetime | None = None,
    ) -> Order:
        """Resolve an OrderStatus.UNKNOWN order after broker reconciliation."""
        with self._lock:
            if idempotency_key not in self._pending_reconciliation:
                raise KeyError(f"no pending UNKNOWN order for idempotency_key={idempotency_key!r}")
            ts = now or datetime.now(timezone.utc)
            pending = self._pending_reconciliation[idempotency_key]
            resolved = pending.transition(resolved_status, timestamp=ts)
            self._pending_reconciliation.pop(idempotency_key, None)
            self._reserved_by_key.pop(idempotency_key, None)
            meta = self._submission_intents.setdefault(idempotency_key, {})
            meta["resolved_status"] = resolved_status.value
            meta["resolved_ts"] = ts.isoformat()
            if broker_order_id:
                meta["broker_order_id"] = broker_order_id
            self._save_intent(resolved, meta, Decimal("0"), ts)
            self.audit_log.append({
                "ts": ts.isoformat(),
                "order_id": str(resolved.order_id),
                "idempotency_key": idempotency_key,
                "verdict": "reconciled",
                "resolved_status": resolved_status.value,
                "broker_order_id": broker_order_id,
            })
            return resolved

    def reconcile_open_orders(
        self,
        lookup_fn: Callable[[str, UUID], OrderStatus | str | tuple[OrderStatus | str, str | None] | None],
        *,
        now: datetime | None = None,
    ) -> dict[str, Order]:
        """D-013 crash-recovery helper: poll broker state for all pending UNKNOWN orders."""
        with self._lock:
            keys = list(self._pending_reconciliation.keys())
            resolved_map: dict[str, Order] = {}
            for key in keys:
                pending = self._pending_reconciliation[key]
                res = lookup_fn(key, pending.order_id)
                if res is None:
                    continue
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
                "submitted_ts": ts.isoformat(),
                "risk_decision_id": decision.risk_decision_id,
            }
            self._submission_intents[order.idempotency_key] = intent_meta
            reserve_amt = (
                submitted.quantity * ref_price
                if ref_price is not None and ref_price > 0
                else Decimal("0")
            )
            if reserve_amt > 0:
                self._reserved_by_key[order.idempotency_key] = reserve_amt
            self._save_intent(submitted, intent_meta, reserve_amt, ts)
            try:
                ack = broker(submitted)
            except Exception as exc:  # fail closed: ambiguous unless confirmed rejected
                if getattr(exc, "confirmed_rejected", False):
                    self._reserved_by_key.pop(order.idempotency_key, None)
                    failed = submitted.transition(OrderStatus.FAILED, timestamp=ts)
                    self._save_intent(failed, intent_meta, Decimal("0"), ts)
                    entry["broker_ack"] = {"error": str(exc), "confirmed_rejected": True}
                    self.audit_log.append(entry)
                    return GatewayDecision(False, failed, ("broker_submit_failed",),
                                           decision.risk_decision_id, entry,
                                           submitted=False)
                unknown = submitted.transition(OrderStatus.UNKNOWN, timestamp=ts)
                self._pending_reconciliation[order.idempotency_key] = unknown
                self._save_intent(unknown, intent_meta, reserve_amt, ts)
                entry["broker_ack"] = {"error": str(exc)}
                entry["submitted"] = True
                entry["reconciliation_required"] = True
                self.audit_log.append(entry)
                return GatewayDecision(False, unknown, ("broker_outcome_unknown",),
                                       decision.risk_decision_id, entry,
                                       submitted=True)
            ack_class = _classify_broker_ack(ack)
            if ack_class == "rejected":
                self._reserved_by_key.pop(order.idempotency_key, None)
                rejected = submitted.transition(OrderStatus.REJECTED, timestamp=ts)
                self._save_intent(rejected, intent_meta, Decimal("0"), ts)
                entry["broker_ack"] = ack
                self.audit_log.append(entry)
                return GatewayDecision(False, rejected, ("broker_rejected",),
                                       decision.risk_decision_id, entry,
                                       submitted=False)
            if ack_class == "unknown":
                unknown = submitted.transition(OrderStatus.UNKNOWN, timestamp=ts)
                self._pending_reconciliation[order.idempotency_key] = unknown
                self._save_intent(unknown, intent_meta, reserve_amt, ts)
                entry["broker_ack"] = ack
                entry["submitted"] = True
                entry["reconciliation_required"] = True
                self.audit_log.append(entry)
                return GatewayDecision(False, unknown, ("broker_ack_ambiguous",),
                                       decision.risk_decision_id, entry,
                                       submitted=True)
            self._reserved_by_key.pop(order.idempotency_key, None)
            acked = submitted.transition(OrderStatus.ACKNOWLEDGED, timestamp=ts)
            self._save_intent(acked, intent_meta, Decimal("0"), ts)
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
