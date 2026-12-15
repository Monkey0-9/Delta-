"""Adversarial regression tests for post-hardening findings D-036 through D-047."""
from __future__ import annotations

import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest

from core.domain.order import Order, OrderSide, OrderStatus, OrderType
from core.oms.gateway import OrderGateway
from risk.firewall.firewall import RiskFirewall
from risk.limits.limits import RiskLimits

_SNAP = dict(current_position=Decimal("0"), data_age_s=0.0, price_source="real")


def _order(qty: str = "10", **kw) -> Order:
    base = dict(
        instrument_id=uuid4(),
        side=OrderSide.BUY,
        quantity=Decimal(qty),
        order_type=OrderType.MARKET,
    )
    base.update(kw)
    return Order(**base)


def test_d036_crash_recovery_loads_persisted_submitted_orders(tmp_path):
    db = tmp_path / "oms.sqlite3"
    gw1 = OrderGateway(firewall=RiskFirewall(), persist_path=db)
    o = _order("10")
    submitted = o.transition(OrderStatus.VALIDATED).transition(OrderStatus.RISK_APPROVED).transition(OrderStatus.SUBMITTED)
    gw1._save_intent(submitted, {"ref_price": "100"}, Decimal("1000"), datetime.now(timezone.utc))

    # Simulate process restart: new gateway instance must recover SUBMITTED order
    gw2 = OrderGateway(firewall=RiskFirewall(), persist_path=db)
    assert o.idempotency_key in gw2._pending_reconciliation
    assert gw2.reserved_notional == Decimal("1000")

    # Duplicate retry must be blocked until reconciled
    d_dup = gw2.submit(o, ref_price=Decimal("100"), authorized=True, role="risk_officer", **_SNAP)
    assert d_dup.approved is False
    assert "idempotency_reconciliation_required" in d_dup.reasons

    resolved = gw2.reconcile_open_orders(lambda k, oid: (OrderStatus.ACKNOWLEDGED, "BRK-99"))
    assert resolved[o.idempotency_key].status == OrderStatus.ACKNOWLEDGED
    gw2.settle_order(o.idempotency_key, OrderStatus.FILLED)
    assert gw2.reserved_notional == Decimal("0")


def test_d037_open_order_keeps_reservation_until_terminal_settlement():
    fw = RiskFirewall(limits=RiskLimits(
        max_gross_exposure=Decimal("1500"),
        max_leverage=Decimal("10"),
        max_order_qty=Decimal("1000"),
        max_order_notional=Decimal("5000"),
        max_intraday_position=Decimal("1000"),
        max_position_notional=Decimal("5000"),
    ))
    gw = OrderGateway(firewall=fw)
    o1 = _order("10")
    d1 = gw.submit(
        o1, ref_price=Decimal("100"), authorized=True, role="risk_officer",
        broker=lambda o: {"status": "open", "broker_order_id": "BRK-1"},
        portfolio_gross=Decimal("0"), portfolio_equity=Decimal("10000"),
        **_SNAP,
    )
    assert d1.approved is True
    assert gw.reserved_notional == Decimal("1000")

    # Second 10-share order ($1000) would breach $1500 gross cap while o1 is open
    d2 = gw.submit(
        _order("10"), ref_price=Decimal("100"), authorized=True, role="risk_officer",
        broker=lambda o: {"status": "open", "broker_order_id": "BRK-2"},
        portfolio_gross=Decimal("0"), portfolio_equity=Decimal("10000"),
        **_SNAP,
    )
    assert d2.approved is False
    assert "gross_exposure_breach" in d2.reasons

    # Partial fill of 6 shares reduces reservation to 4 * 100 = 400
    gw.settle_order(o1.idempotency_key, OrderStatus.PARTIALLY_FILLED, filled_quantity=Decimal("6"))
    assert gw.reserved_notional == Decimal("400")

    # Terminal fill releases remaining reservation
    gw.settle_order(o1.idempotency_key, OrderStatus.FILLED, filled_quantity=Decimal("10"))
    assert gw.reserved_notional == Decimal("0")


def test_d038_reconcile_open_orders_runs_io_outside_lock():
    gw = OrderGateway(firewall=RiskFirewall())
    o = _order("5")
    gw.submit(
        o, ref_price=Decimal("100"), authorized=True, role="risk_officer",
        broker=lambda _: (_ for _ in ()).throw(TimeoutError("net timeout")),
        **_SNAP,
    )
    lock_acquired_by_worker = []

    def lookup(key, oid):
        # Verify another thread can acquire gw._lock while lookup_fn is running
        t = threading.Thread(target=lambda: lock_acquired_by_worker.append(gw._lock.acquire(timeout=0.5)))
        t.start()
        t.join()
        if lock_acquired_by_worker and lock_acquired_by_worker[-1]:
            # Acquired by worker? Release in worker—actually acquire/release in same thread:
            pass
        return (OrderStatus.ACKNOWLEDGED, "BRK-REC")

    def lookup_clean(key, oid):
        acquired = False
        def probe():
            nonlocal acquired
            if gw._lock.acquire(timeout=0.5):
                acquired = True
                gw._lock.release()
        t = threading.Thread(target=probe)
        t.start()
        t.join()
        lock_acquired_by_worker.append(acquired)
        return (OrderStatus.ACKNOWLEDGED, "BRK-REC")

    res = gw.reconcile_open_orders(lookup_clean)
    assert lock_acquired_by_worker == [True]
    assert res[o.idempotency_key].status == OrderStatus.ACKNOWLEDGED


def test_d039_sqlite_failure_preserves_in_memory_state(tmp_path, monkeypatch):
    db = tmp_path / "oms.sqlite3"
    gw = OrderGateway(firewall=RiskFirewall(), persist_path=db)
    o = _order("10")
    gw.submit(
        o, ref_price=Decimal("100"), authorized=True, role="risk_officer",
        broker=lambda _: {"status": "weird"},
        **_SNAP,
    )
    assert o.idempotency_key in gw._pending_reconciliation
    assert gw.reserved_notional == Decimal("1000")

    def fail_save(*a, **kw):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(gw, "_save_intent", fail_save)
    with pytest.raises(sqlite3.OperationalError):
        gw.reconcile(o.idempotency_key, OrderStatus.FILLED)

    # In-memory state must remain untouched
    assert o.idempotency_key in gw._pending_reconciliation
    assert gw.reserved_notional == Decimal("1000")


def test_d040_reconcile_open_orders_isolates_per_order_failures():
    gw = OrderGateway(firewall=RiskFirewall())
    orders = [_order("5"), _order("5"), _order("5")]
    for o in orders:
        gw.submit(
            o, ref_price=Decimal("100"), authorized=True, role="risk_officer",
            broker=lambda _: (_ for _ in ()).throw(ConnectionError("drop")),
            **_SNAP,
        )

    def lookup(key, oid):
        if key == orders[0].idempotency_key:
            raise TimeoutError("broker timeout for order 0")
        if key == orders[1].idempotency_key:
            return "not_a_valid_status"
        return (OrderStatus.FILLED, "BRK-3")

    res = gw.reconcile_open_orders(lookup)
    assert orders[2].idempotency_key in res
    assert orders[0].idempotency_key in gw._pending_reconciliation
    assert orders[1].idempotency_key in gw._pending_reconciliation
    assert gw.last_reconcile_metrics["attempted"] == 3
    assert gw.last_reconcile_metrics["resolved"] == 1
    assert gw.last_reconcile_metrics["failed"] == 2


def test_d041_corporate_action_requires_price_date_and_compounds_splits():
    from data.tick_pit.corporate_actions import ActionType, CorporateAction, CorporateActionHandler

    h = CorporateActionHandler()
    h.add_action(CorporateAction(
        action_id="ca-1", symbol="AAPL", action_type=ActionType.STOCK_SPLIT,
        announcement_date=date(2020, 8, 1), ex_date=date(2020, 8, 31),
        record_date=date(2020, 8, 25), split_ratio=4.0,
    ))
    h.add_action(CorporateAction(
        action_id="ca-2", symbol="AAPL", action_type=ActionType.STOCK_SPLIT,
        announcement_date=date(2024, 1, 15), ex_date=date(2024, 2, 1),
        record_date=date(2024, 1, 25), split_ratio=2.0,
    ))

    with pytest.raises(ValueError, match="price_date is required"):
        h.adjust_price_for_split(800.0, "AAPL", datetime(2024, 3, 1, tzinfo=timezone.utc))

    # Price from 2020-01-01 experiences both 4x and 2x splits -> 800 / 8 = 100
    adj_old, _ = h.adjust_price_for_split(
        800.0, "AAPL", datetime(2024, 3, 1, tzinfo=timezone.utc), price_date=date(2020, 1, 1)
    )
    assert abs(adj_old - 100.0) < 1e-9

    # Price from 2022-01-01 only experiences the 2024 2x split -> 200 / 2 = 100
    adj_mid, _ = h.adjust_price_for_split(
        200.0, "AAPL", datetime(2024, 3, 1, tzinfo=timezone.utc), price_date=date(2022, 1, 1)
    )
    assert abs(adj_mid - 100.0) < 1e-9


def test_d042_d043_auth_fails_closed_when_token_unset(monkeypatch, tmp_path):
    monkeypatch.delenv("DELTA_UNLOCK_TOKEN", raising=False)
    monkeypatch.setenv("DELTA_HOME", str(tmp_path))

    from delta_os.service_config import set_value
    ok, msg, _ = set_value("max_dd_pct", 5.0, role="RISK_OFFICER", auth_token=None)
    assert ok is False
    assert "DELTA_UNLOCK_TOKEN" in msg

    from delta_os.bridge import DeltaBridge
    bridge = DeltaBridge()
    res = bridge.cancel("ORD-1", token=None, role="risk_officer")
    assert res["status"] == "DENIED"


def test_d044_d045_bridge_quote_preserves_observation_ts_and_flags_stale():
    from delta_os.bridge import DeltaBridge

    bridge = DeltaBridge()
    idx = pd.date_range(end=datetime.now(timezone.utc) - timedelta(days=2), periods=30, freq="1h", tz="UTC")
    stale_df = pd.DataFrame({
        "open": np.linspace(100, 110, 30),
        "high": np.linspace(101, 111, 30),
        "low": np.linspace(99, 109, 30),
        "close": np.linspace(100.5, 110.5, 30),
        "volume": np.full(30, 1000.0),
    }, index=idx)

    class _FakeQ:
        frame = stale_df
        provenance = "TIER1"

    bridge.term.data.quote = lambda sym: _FakeQ()
    out = bridge.quote("AAPL")
    assert out["freshness"] == "STALE"
    assert out["observation_ts"] == idx[-1].isoformat()
    assert out["data_age_s"] > 300.0


def test_d046_causal_features_unchanged_under_future_perturbation():
    from research.real_loop import features as F

    idx = pd.date_range("2023-01-01", periods=120, freq="B", tz="UTC")
    rng = np.random.default_rng(7)
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.015, size=120)))
    df1 = pd.DataFrame({
        "open": close * 0.99,
        "high": close * 1.01,
        "low": close * 0.98,
        "close": close,
        "volume": rng.uniform(1e5, 2e5, size=120),
    }, index=idx)
    df2 = df1.copy()
    df2.iloc[90:, df2.columns.get_loc("close")] *= 3.0  # massive future shock

    f1 = F.compute_features(df1, "TEST", "h1")
    f2 = F.compute_features(df2, "TEST", "h2")
    assert np.allclose(f1.iloc[:85].to_numpy(), f2.iloc[:85].to_numpy(), atol=1e-6)


def test_d047_ack_without_broker_order_id_lands_unknown():
    gw = OrderGateway(firewall=RiskFirewall())
    d = gw.submit(
        _order("10"), ref_price=Decimal("100"), authorized=True, role="risk_officer",
        broker=lambda o: {"accepted": True},
        **_SNAP,
    )
    assert d.approved is False
    assert d.order.status == OrderStatus.UNKNOWN
    assert "broker_ack_ambiguous" in d.reasons
