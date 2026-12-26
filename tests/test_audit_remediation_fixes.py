"""Regression tests for the 13 verified audit & safety remediation fixes."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import shutil
import uuid

import pytest


def test_emergency_halt_activates_local_kill_before_broker_cancel(tmp_path, monkeypatch):
    """Issue 1: kill_all must activate local kill switch BEFORE broker cancel_all."""
    monkeypatch.setenv("DELTA_HOME", str(tmp_path))
    from delta_os.safety import SafetyState

    state = SafetyState(require_auth=True)
    observed = {}

    class _SpyAdapter:
        name = "spy_broker"

        def cancel_all(self):
            observed["kill_active_during_cancel"] = state.kill.active
            observed["mode_during_cancel"] = state.mode
            return {"cancelled": 1}

    receipt = state.kill_all([_SpyAdapter()], actor="ops", role="RISK_OFFICER")
    assert observed["kill_active_during_cancel"] is True
    assert observed["mode_during_cancel"] == "HALTED"
    assert receipt["layer1_cancelled"] == 1
    assert receipt["layer3_freeze"] == "HALTED"


def test_core_unlock_rejects_role_without_token_when_env_unset(tmp_path, monkeypatch):
    """Issue 3: unlock(role=...) without token must fail when DELTA_UNLOCK_TOKEN is unset."""
    from delta_os.safety import SafetyError, SafetyState

    monkeypatch.setenv("DELTA_HOME", str(tmp_path))
    monkeypatch.delenv("DELTA_UNLOCK_TOKEN", raising=False)
    state = SafetyState(require_auth=True)
    state.kill_all([], actor="ops", role="RISK_OFFICER")

    with pytest.raises(SafetyError):
        state.unlock(actor="ops", reason="test", role="RISK_OFFICER")
    assert state.mode == "HALTED"


def test_malformed_fill_ack_moves_order_to_pending_reconciliation(tmp_path):
    """Issue 4: malformed fill acks must transition to UNKNOWN and enter _pending_reconciliation."""
    from core.domain.order import Order, OrderSide, OrderStatus, OrderType, TimeInForce
    from core.oms.gateway import OrderGateway
    from risk.kill_switch.kill_switch import KillSwitchBoard
    from risk.firewall.firewall import RiskFirewall
    from risk.limits.limits import RiskLimits
    from security.authorization import Role

    board = KillSwitchBoard()
    fw = RiskFirewall(limits=RiskLimits(), kill_switch=board)
    gw = OrderGateway(firewall=fw, persist_path=tmp_path / "oms.db")

    order = Order(
        order_id="ord-malformed-1",
        instrument_id="AAPL",
        side=OrderSide.BUY,
        quantity=Decimal("10"),
        order_type=OrderType.MARKET,
        time_in_force=TimeInForce.DAY,
        idempotency_key=f"idem-{uuid.uuid4().hex}",
    )

    def _bad_broker(_submitted):
        return {"accepted": True, "broker_order_id": "BRK-1", "status": "partially_filled", "filled_qty": "not-a-number"}

    dec = gw.submit(
        order,
        ref_price=Decimal("150"),
        current_position=Decimal("0"),
        data_age_s=0.1,
        authorized=True,
        price_source="paper",
        broker=_bad_broker,
        actor="trader",
        role=Role.RISK_OFFICER,
    )
    assert dec.submitted is True
    assert dec.approved is False
    assert dec.order.status == OrderStatus.UNKNOWN
    assert "broker_ack_malformed_fill" in dec.reasons
    assert order.idempotency_key in gw._pending_reconciliation


def test_tick_pit_offset_timestamps_no_future_leak_and_preserves_payload(tmp_path):
    """Issues 5 & 6: PIT query_as_of must respect timezone offsets and reconstruct Quote/Trade data."""
    from data.tick_pit.pit_store import PITQuery, PITStore, PITStorageType
    from data.tick_pit.tick_data import Quote, TickData, TickType, Trade
    from data.tick_pit.timestamps import DataTimestamps

    store = PITStore(storage_type=PITStorageType.SQLITE, db_path=str(tmp_path / "pit.db"))
    try:
        # 12:00 UTC as_of
        as_of_utc = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        # Future tick: 10:00-05:00 == 15:00 UTC (must NOT be returned!)
        tz_minus_5 = timezone(timedelta(hours=-5))
        future_avail = datetime(2026, 1, 1, 10, 0, 0, tzinfo=tz_minus_5)
        future_quote = Quote(symbol="AAPL", exchange="NASDAQ", bid_price=200.0, ask_price=200.5, bid_size=10.0, ask_size=10.0, timestamp=future_avail)
        store.store_tick(
            TickData.from_quote(future_quote),
            DataTimestamps(
                event_time=future_avail,
                source_timestamp=future_avail,
                publication_timestamp=future_avail,
                available_timestamp=future_avail,
            ),
        )

        # Past tick: 17:00+05:30 == 11:30 UTC (MUST be returned with Quote payload!)
        tz_plus_530 = timezone(timedelta(hours=5, minutes=30))
        past_avail = datetime(2026, 1, 1, 17, 0, 0, tzinfo=tz_plus_530)
        past_trade = Trade(symbol="AAPL", exchange="NASDAQ", price=195.25, quantity=50.0, timestamp=past_avail)
        store.store_tick(
            TickData.from_trade(past_trade),
            DataTimestamps(
                event_time=past_avail,
                source_timestamp=past_avail,
                publication_timestamp=past_avail,
                available_timestamp=past_avail,
            ),
        )

        snap = store.query_as_of(PITQuery(symbol="AAPL", as_of=as_of_utc, data_types={TickType.QUOTE, TickType.TRADE}))
        assert len(snap.ticks) == 1
        assert snap.ticks[0].data is not None
        assert isinstance(snap.ticks[0].data, Trade)
        assert snap.ticks[0].data.price == pytest.approx(195.25)
        assert snap.ticks[0].data.quantity == pytest.approx(50.0)
    finally:
        store.close()


def test_python_risk_allows_closing_order_at_gross_exposure_limit(tmp_path):
    """Issue 7 (Python): position-closing order at max_gross_exposure must be allowed."""
    from core.domain.order import Order, OrderSide, OrderType, TimeInForce
    from core.oms.gateway import OrderGateway
    from risk.kill_switch.kill_switch import KillSwitchBoard
    from risk.firewall.firewall import RiskFirewall
    from risk.limits.limits import RiskLimits
    from security.authorization import Role

    board = KillSwitchBoard()
    limits = RiskLimits(max_gross_exposure=Decimal("15000"), max_position_notional=Decimal("15000"), max_leverage=Decimal("2"))
    fw = RiskFirewall(limits=limits, kill_switch=board)
    gw = OrderGateway(firewall=fw, persist_path=tmp_path / "oms_close.db")

    close_order = Order(
        order_id="ord-close-1",
        instrument_id="AAPL",
        side=OrderSide.SELL,
        quantity=Decimal("100"),
        order_type=OrderType.MARKET,
        time_in_force=TimeInForce.DAY,
        idempotency_key=f"close-{uuid.uuid4().hex}",
    )

    dec = gw.submit(
        close_order,
        ref_price=Decimal("150"),
        current_position=Decimal("100"),
        portfolio_gross=Decimal("15000"),
        portfolio_equity=Decimal("10000"),
        data_age_s=0.1,
        authorized=True,
        price_source="paper",
        broker=lambda _o: {"accepted": True, "broker_order_id": "BRK-CLOSE-1", "status": "filled"},
        actor="trader",
        role=Role.RISK_OFFICER,
    )
    assert dec.approved is True
    assert dec.submitted is True


def test_market_pit_store_timezone_and_data_router_news_pubdate(monkeypatch):
    """Issue 13: data/market/pit_store.py and delta_os/data_router.py must have timezone imported."""
    from data.market.pit_store import PITRecord, PointInTimeStore
    import delta_os.data_router as dr

    store = PointInTimeStore(db_path=":memory:")
    now = datetime(2026, 1, 2, 14, 0, 0)  # naive datetime exercises .replace(tzinfo=timezone.utc)
    rec = PITRecord(
        symbol="MSFT",
        timestamp=now,
        pit_timestamp=now,
        data_type="quote",
        data={"price": 400.0},
    )
    store.store_record(rec)
    rows = store.get_time_series("MSFT", now - timedelta(hours=1), now + timedelta(hours=1), "quote", as_of=now + timedelta(hours=1))
    assert len(rows) == 1

    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><item>
      <title>MSFT beats earnings</title>
      <link>https://example.com/msft</link>
      <pubDate>Fri, 02 Jan 2026 14:00:00 GMT</pubDate>
    </item></channel></rss>"""

    class _Resp:
        status_code = 200
        content = rss_xml

    monkeypatch.setattr("httpx.get", lambda *a, **kw: _Resp())
    news = dr.news_sentiment("MSFT", limit=5)
    assert news["items"][0]["published"] == "2026-01-02T14:00:00+00:00"


def test_java_orderbook_rejects_duplicate_ids_and_tracks_partial_cumqty():
    """Issues 8 & 11: Java OrderBook rejects duplicate clOrdId and reports accurate cumQuantity."""
    if shutil.which("java") is None:
        pytest.skip("java not available")
    from execution.adapters.java_gateway_adapter import JavaGatewayAdapter

    gw = JavaGatewayAdapter(port=9006, auto_spawn=True)
    gw.start()
    try:
        uid = uuid.uuid4().hex[:6].upper()
        sym = f"TSLA_{uid}"
        buy_id = f"BUY-{uid}"
        sell1_id = f"SELL1-{uid}"
        sell2_id = f"SELL2-{uid}"

        # Resting sell 40
        gw.match_order(cl_ord_id=sell1_id, symbol=sym, side="SELL", order_type="LMT", price_dollars=250.0, quantity=40)
        # Incoming buy 100 -> fills 40, rests 60
        r_buy = gw.match_order(cl_ord_id=buy_id, symbol=sym, side="BUY", order_type="LMT", price_dollars=250.0, quantity=100)
        assert any(r["cl_ord_id"] == buy_id and r["cum_qty"] == 40 for r in r_buy)

        # Duplicate buy_id must be rejected (exec_type=8), not re-executed
        r_dup = gw.match_order(cl_ord_id=buy_id, symbol=sym, side="BUY", order_type="LMT", price_dollars=250.0, quantity=100)
        assert len(r_dup) == 1
        assert r_dup[0]["exec_type"] == 8

        # Second sell 60 fills the remaining 60 of buy_id; cum_qty must be 100 (40 + 60), not 60!
        r_sell2 = gw.match_order(cl_ord_id=sell2_id, symbol=sym, side="SELL", order_type="LMT", price_dollars=250.0, quantity=60)
        buy_final = next(r for r in r_sell2 if r["cl_ord_id"] == buy_id)
        assert buy_final["fill_qty"] == 60
        assert buy_final["cum_qty"] == 100
        assert buy_final["exec_type"] == 2
    finally:
        gw.stop()
