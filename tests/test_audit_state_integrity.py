from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4
import pytest
from core.domain.order import Order, OrderSide, OrderStatus
from core.oms.gateway import OrderGateway
from risk.firewall.firewall import RiskFirewall

def seed(path):
    gateway = OrderGateway(RiskFirewall(), persist_path=path)
    order = Order(uuid4(), OrderSide.BUY, Decimal('10'), status=OrderStatus.ACKNOWLEDGED)
    gateway._save_intent(order, {'ref_price': '100'}, Decimal('1000'), datetime.now(timezone.utc))
    return order

def test_stale_gateway_cannot_overwrite_durable_fill(tmp_path):
    path = tmp_path / 'oms.db'
    order = seed(path)
    first = OrderGateway(RiskFirewall(), persist_path=path)
    stale = OrderGateway(RiskFirewall(), persist_path=path)
    first.settle_order(order.idempotency_key, OrderStatus.FILLED, filled_quantity=Decimal('10'))
    with pytest.raises(ValueError, match='state_version conflict'):
        stale.settle_order(order.idempotency_key, OrderStatus.PARTIALLY_FILLED, filled_quantity=Decimal('3'))
    with first._connect_store() as connection:
        row = connection.execute('SELECT status, state_version FROM oms_gateway_intents').fetchone()
    assert row['status'] == 'filled'
    assert row['state_version'] == 2
    assert stale.reserved_notional == Decimal('1000')

def test_partial_fill_quantity_survives_return_and_restart(tmp_path):
    path = tmp_path / 'oms.db'
    order = seed(path)
    gateway = OrderGateway(RiskFirewall(), persist_path=path)
    result = gateway.settle_order(order.idempotency_key, OrderStatus.PARTIALLY_FILLED, filled_quantity=Decimal('3'))
    assert result.filled_quantity == Decimal('3')
    assert result.remaining_quantity == Decimal('7')
    restored = OrderGateway(RiskFirewall(), persist_path=path)
    assert restored._open_orders[order.idempotency_key].filled_quantity == Decimal('3')
    assert restored.reserved_notional == Decimal('700')
