from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4
import threading
import time
import pytest
from core.domain.order import Order, OrderSide, OrderStatus
from core.oms.gateway import OrderGateway
from risk.firewall.firewall import RiskFirewall
from risk.limits.limits import RiskLimits

def gateway(path=None):
    return OrderGateway(RiskFirewall(RiskLimits(max_gross_exposure=Decimal('1500'))), persist_path=path)

def order():
    return Order(uuid4(), OrderSide.BUY, Decimal('10'))

def submit(g, o):
    return g.submit(o, ref_price=Decimal('100'), current_position=Decimal('0'), data_age_s=0,
                    authorized=True, role='risk_officer', price_source='real',
                    portfolio_gross=Decimal('0'), portfolio_equity=Decimal('10000'),
                    broker=lambda o: {'status':'open','broker_order_id':str(o.order_id)})

def test_shared_reservations_across_instances(tmp_path):
    a, b = gateway(tmp_path/'oms.db'), gateway(tmp_path/'oms.db')
    assert submit(a, order()).approved
    second = submit(b, order())
    assert not second.approved
    assert 'shared_reservation_limit_breach' in second.reasons

def test_reconciliation_deadline_does_not_wait_for_worker():
    g = gateway()
    o = order()
    assert submit(g, o).approved
    release, completed = threading.Event(), threading.Event()
    result = {}
    def lookup(*args):
        release.wait(3)
        return OrderStatus.FILLED
    def run():
        result['value'] = g.reconcile_open_orders(lookup, timeout_s=0.02, max_workers=1)
        completed.set()
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert completed.wait(0.5), 'reconciliation waited for timed-out callback'
        assert result['value'] == {}
        assert g.reserved_notional == Decimal('1000')
    finally:
        release.set()
        worker.join(4)

@pytest.mark.parametrize('initial,target', [(OrderStatus.SUBMITTED,OrderStatus.FILLED),
                                           (OrderStatus.ACKNOWLEDGED,OrderStatus.CANCELLED)])
def test_authoritative_reconciliation_crosses_missed_events(tmp_path, initial, target):
    path = tmp_path/'oms.db'
    g = gateway(path)
    o = order()
    from dataclasses import replace
    g._save_intent(replace(o,status=initial), {'ref_price':'100'},Decimal('1000'),datetime.now(timezone.utc))
    g = gateway(path)
    resolved = g.reconcile(o.idempotency_key,target,broker_order_id='verified-order')
    assert resolved.status == target
    assert g.reserved_notional == 0

def _process_submit(path, ready, start, results, key):
    g = gateway(path)
    o = order()
    if key is not None:
        from dataclasses import replace
        o = replace(o, idempotency_key=key)
    ready.put(True)
    start.wait(10)
    try:
        d = submit(g, o)
        results.put((d.approved, d.reasons))
    except Exception as exc:
        results.put(('error', str(exc)))

@pytest.mark.parametrize('same_key', [False, True])
def test_two_processes_share_atomic_budget_and_keys(tmp_path, same_key):
    import multiprocessing
    ctx = multiprocessing.get_context('spawn')
    path = tmp_path/'oms.db'
    gateway(path)
    ready, results, start = ctx.Queue(), ctx.Queue(), ctx.Event()
    workers = [ctx.Process(target=_process_submit, args=(path, ready, start, results, 'shared-key' if same_key else None)) for _ in range(2)]
    for worker in workers:
        worker.start()
    try:
        for _ in workers:
            assert ready.get(timeout=30)
        start.set()
        outcomes = [results.get(timeout=30) for _ in workers]
        assert sum(value is True for value, _ in outcomes) == 1, outcomes
        assert sum(value is False for value, _ in outcomes) == 1, outcomes
    finally:
        start.set()
        for worker in workers:
            worker.join(10)
            if worker.is_alive():
                worker.terminate()
                worker.join(5)

def test_hung_lookups_have_bounded_capacity_and_cannot_commit_late():
    g = gateway()
    o = order()
    assert submit(g, o).approved
    release = threading.Event()
    calls = []
    def lookup(*args):
        calls.append(1)
        release.wait(5)
        return OrderStatus.FILLED
    try:
        for _ in range(8):
            assert g.reconcile_open_orders(lookup, timeout_s=0.01) == {}
        assert len(calls) == 4
        assert g._open_orders[o.idempotency_key].status == OrderStatus.ACKNOWLEDGED
    finally:
        release.set()
