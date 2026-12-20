from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from uuid import UUID


class RiskVerdict(StrEnum):
    APPROVE = "approve"
    REDUCE = "reduce"
    BLOCK = "block"


@dataclass(frozen=True, slots=True)
class TradeIntent:
    order_id: UUID
    instrument_id: UUID
    side: str  # buy/sell
    quantity: Decimal
    limit_price: Decimal | None = None
    idempotency_key: str = ""
    authorized: bool = False
    price_source: str = "unknown"  # Track data source: "real", "demo_fallback", "synthetic"


@dataclass(frozen=True, slots=True)
class RiskDecision:
    risk_decision_id: str
    decision_id: str
    limits_version: str
    verdict: RiskVerdict
    reasons: tuple[str, ...] = ()


def validate_intent(intent: TradeIntent) -> list[str]:
    errors: list[str] = []
    if not isinstance(intent.quantity, Decimal) or not intent.quantity.is_finite() or intent.quantity <= 0:
        errors.append("quantity must be finite and positive")
    if intent.limit_price is not None and (
        not isinstance(intent.limit_price, Decimal) or not intent.limit_price.is_finite() or intent.limit_price <= 0
    ):
        errors.append("limit price must be finite and positive")
    if intent.side not in ("buy", "sell"):
        errors.append("side must be buy or sell")
    if not isinstance(intent.idempotency_key, str) or not intent.idempotency_key.strip():
        errors.append("idempotency_key required")
    if intent.authorized is not True:
        errors.append("missing authorization")
    # W94: Reject trades with synthetic or demo price sources
    if intent.price_source in ("demo_fallback", "synthetic", "hash_seeded"):
        errors.append(f"price_source {intent.price_source} not allowed in production")
    return errors
