"""EMS: execution-management routing with no venue bypass.

Institutional invariant: the ONLY sanctioned path from intent to broker is
``Strategy/AI -> OrderGateway -> RiskFirewall -> broker adapter``. A direct
``AI -> venue`` call that skips kill/firewall/idempotency/audit is a P0
safety violation.

This adapter therefore refuses to touch the venue unless a gateway or
firewall is bound (constructor-injected, ``None`` by default so unbound
construction never silently fills). When bound, every submission is
admission-checked through the firewall path and audit-logged — including
refusals. The venue is never called on the bypass path.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Protocol
from uuid import NAMESPACE_URL, uuid5


class BrokerError(Exception):
    """Raised when a submission bypasses the sanctioned OrderGateway path."""


@dataclass(frozen=True, slots=True)
class ExecutionRequest:

    order_id: str
    asset: str
    quantity: float


@dataclass(frozen=True, slots=True)
class ExecutionAck:

    order_id: str
    accepted: bool
    broker_order_id: str | None
    message: str


@dataclass(frozen=True, slots=True)
class ExecutionRiskContext:
    """Observed position and quote inputs supplied by the caller for admission."""

    ref_price: Decimal
    current_position: Decimal
    data_age_s: float
    price_source: str
    current_position_notional: Decimal | None = None
    portfolio_gross: Decimal | None = None
    portfolio_equity: Decimal | None = None
    portfolio_var: Decimal | None = None


class ExecutionVenue(Protocol):

    def submit(
        self,
        request: ExecutionRequest,
    ) -> ExecutionAck:
        ...


def _intent_from_request(request: ExecutionRequest, price_source: str = "unknown"):
    """Map an execution request to a firewall TradeIntent (lazy import).

    Imported lazily so this module stays import-cycle safe: the firewall
    package never imports the EMS package back.

    EMS ExecutionRequest is buy-only: quantity must be positive. There is no
    sell path here (``submit`` already refuses qty <= 0); a non-positive
    quantity raises rather than implying a sell side.
    """
    try:
        from risk.pre_trade.validation import TradeIntent
    except ImportError:  # installed-package layout
        from delta.risk.pre_trade.validation import TradeIntent  # type: ignore

    if request.quantity <= 0:
        raise ValueError(
            "EMS ExecutionRequest is buy-only: quantity must be positive"
        )
    return TradeIntent(
        order_id=uuid5(NAMESPACE_URL, f"ems:{request.order_id}"),
        instrument_id=uuid5(NAMESPACE_URL, f"ems-asset:{request.asset}"),
        side="buy",
        quantity=Decimal(str(request.quantity)).copy_abs(),
        limit_price=None,
        # The request reached EMS only via the gateway-authorized strategy
        # path; this check enforces kill/limits/stale/idempotency, not the
        # upstream strategy authorization itself.
        idempotency_key=request.order_id,
        authorized=True,
        price_source=price_source,
    )


class EMS:

    def __init__(
        self,
        venue: ExecutionVenue,
        *,
        gateway: Any | None = None,
        firewall: Any | None = None,
    ):
        self.venue = venue
        self.gateway = gateway
        self._firewall = firewall if firewall is not None else (
            getattr(gateway, "firewall", None)
        )
        self.audit_log: list[dict[str, Any]] = []

    def submit_via_gateway(
        self,
        request: ExecutionRequest,
        *,
        risk_context: ExecutionRiskContext | None = None,
    ) -> ExecutionAck:
        """Narrow gateway/firewall seam: admit, then submit, always audited."""
        if self.gateway is None and self._firewall is None:
            raise BrokerError(
                "must route via OrderGateway: EMS has no gateway/firewall bound; "
                "direct AI->venue submission is refused"
            )
        firewall = self._firewall
        if firewall is None and self.gateway is not None:
            firewall = getattr(self.gateway, "firewall", None)
        if firewall is None:
            raise BrokerError(
                "must route via OrderGateway: bound gateway exposes no firewall; "
                "direct AI->venue submission is refused"
            )
        try:
            context = risk_context
            inputs = {} if context is None else {
                "ref_price": context.ref_price,
                "current_position": context.current_position,
                "current_position_notional": context.current_position_notional,
                "data_age_s": context.data_age_s,
                "portfolio_gross": context.portfolio_gross,
                "portfolio_equity": context.portfolio_equity,
                "portfolio_var": context.portfolio_var,
            }
            if context is not None:
                if not context.ref_price.is_finite() or context.ref_price <= 0:
                    raise ValueError("invalid reference price")
                for name in ("current_position", "current_position_notional",
                             "portfolio_gross", "portfolio_equity", "portfolio_var"):
                    value = getattr(context, name)
                    if value is not None and not value.is_finite():
                        raise ValueError(f"non-finite {name}")
            decision = firewall.check(
                _intent_from_request(request, context.price_source if context else "unknown"),
                symbol=request.asset,
                **inputs,
            )
        except Exception as exc:
            # Fail closed: a firewall that errors (including kill-halt
            # exceptions) never admits the order to the venue.
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "order_id": request.order_id,
                "admitted": False,
                "reason": f"firewall error: {exc} (kill)",
                "broker_ack": None,
            }
            self.audit_log.append(entry)
            return ExecutionAck(
                request.order_id,
                False,
                None,
                f"firewall error: {exc} (kill)",
            )
        verdict = getattr(decision.verdict, "value", str(decision.verdict))
        if verdict != "approve":
            reasons = ",".join(decision.reasons)
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "order_id": request.order_id,
                "admitted": False,
                "reason": f"firewall refused: {reasons}",
                "risk_decision_id": getattr(decision, "risk_decision_id", ""),
                "broker_ack": None,
            }
            self.audit_log.append(entry)
            return ExecutionAck(
                request.order_id,
                False,
                None,
                f"firewall refused: {reasons}",
            )
        ack = None
        try:
            ack = self.venue.submit(request)
        except Exception as exc:
            # A timeout can occur after the broker accepted the order. Retain
            # its key until authoritative reconciliation proves its outcome.
            reason = f"venue outcome unknown; reconciliation required: {exc}"
            self.audit_log.append({
                "ts": datetime.now(timezone.utc).isoformat(),
                "order_id": request.order_id,
                "admitted": True,
                "reason": reason,
                "risk_decision_id": getattr(decision, "risk_decision_id", ""),
                "broker_ack": None,
            })
            return ExecutionAck(request.order_id, False, None, reason)
        self.audit_log.append({
            "ts": datetime.now(timezone.utc).isoformat(),
            "order_id": request.order_id,
            "admitted": True,
            "reason": "firewall approved",
            "risk_decision_id": getattr(decision, "risk_decision_id", ""),
            "broker_ack": {
                "accepted": ack.accepted,
                "broker_order_id": ack.broker_order_id,
            },
        })
        return ack

    def submit(
        self,
        request: ExecutionRequest,
        *,
        risk_context: ExecutionRiskContext | None = None,
    ) -> ExecutionAck:

        if not math.isfinite(request.quantity) or request.quantity <= 0:
            raise ValueError(
                "invalid execution quantity"
            )

        return self.submit_via_gateway(
            request, risk_context=risk_context
        )
