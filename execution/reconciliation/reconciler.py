from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from execution.fills.fill import Fill


class ReconciliationError(RuntimeError):
    pass


class ExecutionReconciler:

    @staticmethod
    def check_unknown_order(order_id: UUID, known: set[UUID]) -> None:
        if order_id not in known:
            raise ReconciliationError("Unknown order on reconciliation: incident raised.")

    @staticmethod
    def validate_fill(
        *,
        order_id: UUID,
        expected_quantity: Decimal,
        already_filled: Decimal,
        fill: Fill,
    ) -> None:
        if (not isinstance(expected_quantity, Decimal) or not expected_quantity.is_finite()
                or expected_quantity <= 0 or not isinstance(already_filled, Decimal)
                or not already_filled.is_finite() or already_filled < 0):
            raise ReconciliationError("Expected and already-filled quantities must be valid finite Decimals.")
        if fill.order_id != order_id:
            raise ReconciliationError(
                "Fill belongs to a different order."
            )

        if fill.quantity <= Decimal("0"):
            raise ReconciliationError(
                "Fill quantity must be positive."
            )

        total_filled = already_filled + fill.quantity

        if total_filled > expected_quantity:
            raise ReconciliationError(
                "Fill exceeds remaining order quantity."
            )
