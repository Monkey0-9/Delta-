"""Institutional audit remediation regression suite (P0-P2 fixes across all subsystems)."""
from __future__ import annotations

import json
import socket
import threading
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest


# ---------------------------------------------------------------------------
# 1. Bridge, Kill-Switch & Security Regressions
# ---------------------------------------------------------------------------

def test_bridge_kill_switch_halts_canonical_pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_HOME", str(tmp_path))
    monkeypatch.setenv("DELTA_UNLOCK_TOKEN", "AUDIT_TOKEN_999")
    from delta_os.bridge import DeltaBridge

    br = DeltaBridge()
    res_kill = br.kill_switch(confirm=True)
    assert res_kill["status"] == "HALTED"
    assert br.pipeline.kill_switch_halted is True

    cycle = br.pipeline.run_cycle(symbols=["SPY"])
    assert cycle["blocked_reason"] is not None
    assert "BLOCKED" in cycle["blocked_reason"]

    res_unlock = br.unlock(actor="ops", reason="post_test", token="AUDIT_TOKEN_999", role="risk_officer")
    assert res_unlock["status"] == "UNLOCKED"
    assert br.pipeline.kill_switch_halted is False


def test_bridge_cancel_frozen_canonical_order(tmp_path, monkeypatch):
    monkeypatch.setenv("DELTA_HOME", str(tmp_path))
    monkeypatch.setenv("DELTA_UNLOCK_TOKEN", "AUDIT_TOKEN_999")
    from core.canonical_pipeline import CanonicalOrder, CanonicalOrderStatus, OrderSide
    from delta_os.bridge import DeltaBridge

    br = DeltaBridge()
    br.pipeline.orders["ORD-FROZEN-1"] = CanonicalOrder(
        order_id="ORD-FROZEN-1",
        symbol="SPY",
        side=OrderSide.BUY,
        quantity=10.0,
        order_type="LIMIT",
        price=500.0,
        status=CanonicalOrderStatus.SUBMITTED,
        created_at=datetime.now(timezone.utc),
        idempotency_key="ORD-FROZEN-1",
    )
    out = br.cancel(order_id="ORD-FROZEN-1", token="AUDIT_TOKEN_999")
    assert out["cancelled"] is True
    assert br.pipeline.orders["ORD-FROZEN-1"].status == CanonicalOrderStatus.CANCELLED


def test_bridge_http_csrf_origin_and_session_token(tmp_path, monkeypatch):
    from delta_os.bridge import PairingTokenRegistry, run_network_server

    monkeypatch.setenv("DELTA_HOME", str(tmp_path))
    monkeypatch.setenv("DELTA_REQUIRE_RPC_AUTH", "1")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    ready = threading.Event()
    th = threading.Thread(
        target=run_network_server,
        kwargs={"hostname": "127.0.0.1", "port": port, "timeout": 15.0, "ready_event": ready},
        daemon=True,
    )
    th.start()
    assert ready.wait(timeout=5.0)
    base = f"http://127.0.0.1:{port}"

    # 1. Disallowed Origin -> 403
    req_bad_origin = urllib.request.Request(
        f"{base}/rpc",
        data=json.dumps({"jsonrpc": "2.0", "method": "ping", "id": 1}).encode(),
        headers={"Content-Type": "application/json", "Origin": "https://evil.example.com"},
    )
    with pytest.raises(urllib.error.HTTPError) as exc_orig:
        urllib.request.urlopen(req_bad_origin, timeout=3.0)
    assert exc_orig.value.code == 403

    # 2. CORS simple POST with text/plain -> 415
    req_bad_ctype = urllib.request.Request(
        f"{base}/rpc",
        data=json.dumps({"jsonrpc": "2.0", "method": "ping", "id": 2}).encode(),
        headers={"Content-Type": "text/plain"},
    )
    with pytest.raises(urllib.error.HTTPError) as exc_ctype:
        urllib.request.urlopen(req_bad_ctype, timeout=3.0)
    assert exc_ctype.value.code == 415

    # 3. Pair once -> get reusable session_token for multiple /rpc calls
    raw_token, _ = PairingTokenRegistry.generate_token(ttl_seconds=120)
    pair_req = urllib.request.Request(
        f"{base}/pair",
        data=json.dumps({"token": raw_token}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(pair_req, timeout=3.0) as resp:
        pair_data = json.loads(resp.read().decode())
    assert pair_data["paired"] is True
    sess_tok = pair_data["session_token"]
    assert sess_tok

    for i in range(2):
        rpc_req = urllib.request.Request(
            f"{base}/rpc",
            data=json.dumps({"jsonrpc": "2.0", "method": "get_state", "id": 10 + i}).encode(),
            headers={
                "Content-Type": "application/json",
                "Origin": "http://127.0.0.1:3000",
                "Authorization": f"Bearer {sess_tok}",
            },
        )
        with urllib.request.urlopen(rpc_req, timeout=3.0) as resp:
            assert resp.status == 200
            assert resp.headers.get("Access-Control-Allow-Origin") == "http://127.0.0.1:3000"


# ---------------------------------------------------------------------------
# 2. OMS, Risk & Execution Regressions
# ---------------------------------------------------------------------------

def test_gateway_partial_fill_ack_and_no_key_burn_on_ceiling(tmp_path):
    from core.domain.order import Order, OrderSide, OrderStatus
    from core.oms.gateway import OrderGateway
    from risk.firewall.firewall import RiskFirewall
    from risk.limits.limits import RiskLimits

    db = tmp_path / "oms.db"
    gw = OrderGateway(
        RiskFirewall(RiskLimits(max_gross_exposure=Decimal("1200"))),
        persist_path=db,
    )
    gw2 = OrderGateway(
        RiskFirewall(RiskLimits(max_gross_exposure=Decimal("1200"))),
        persist_path=db,
    )
    inst = uuid4()
    o1 = Order(inst, OrderSide.BUY, Decimal("10"), idempotency_key="partial-1")
    d1 = gw.submit(
        o1,
        ref_price=Decimal("100"),
        current_position=Decimal("0"),
        data_age_s=0.0,
        authorized=True,
        role="risk_officer",
        price_source="real",
        portfolio_gross=Decimal("0"),
        portfolio_equity=Decimal("10000"),
        broker=lambda o: {"status": "partially_filled", "filled": 4, "broker_order_id": "BRK-1"},
    )
    assert d1.approved is True
    assert d1.order.status == OrderStatus.PARTIALLY_FILLED
    assert d1.order.filled_quantity == Decimal("4")
    assert gw.reserved_notional == Decimal("600")

    # Separate gateway instance sharing DB hits shared_reservation_limit_breach WITHOUT burning key
    o2 = Order(inst, OrderSide.BUY, Decimal("8"), idempotency_key="retryable-key")
    d2 = gw2.submit(
        o2,
        ref_price=Decimal("100"),
        current_position=Decimal("0"),
        data_age_s=0.0,
        authorized=True,
        role="risk_officer",
        price_source="real",
        portfolio_gross=Decimal("0"),
        portfolio_equity=Decimal("10000"),
        broker=lambda o: {"status": "open", "broker_order_id": "BRK-2"},
    )
    assert d2.approved is False
    assert "shared_reservation_limit_breach" in d2.reasons
    assert "retryable-key" not in gw2.firewall._seen_keys


def test_gateway_cross_instance_per_instrument_position_cap(tmp_path):
    from core.domain.order import Order, OrderSide
    from core.oms.gateway import OrderGateway
    from risk.firewall.firewall import RiskFirewall
    from risk.limits.limits import RiskLimits

    db = tmp_path / "oms_pos.db"
    limits = RiskLimits(max_intraday_position=Decimal("15"), max_gross_exposure=Decimal("100000"))
    g1 = OrderGateway(RiskFirewall(limits), persist_path=db)
    g2 = OrderGateway(RiskFirewall(limits), persist_path=db)
    inst = uuid4()

    d1 = g1.submit(
        Order(inst, OrderSide.BUY, Decimal("10")),
        ref_price=Decimal("100"),
        current_position=Decimal("0"),
        data_age_s=0.0,
        authorized=True,
        role="risk_officer",
        price_source="real",
        broker=lambda o: {"status": "open", "broker_order_id": "B-1"},
    )
    assert d1.approved is True

    d2 = g2.submit(
        Order(inst, OrderSide.BUY, Decimal("10")),
        ref_price=Decimal("100"),
        current_position=Decimal("0"),
        data_age_s=0.0,
        authorized=True,
        role="risk_officer",
        price_source="real",
        broker=lambda o: {"status": "open", "broker_order_id": "B-2"},
    )
    assert d2.approved is False
    assert "shared_position_limit_breach" in d2.reasons


def test_realtime_risk_monitor_and_regulatory_and_emergency():
    from risk.emergency.criteria import EmergencyCriteria
    from risk.emergency.monitor import EmergencyMonitor, MarketState
    from risk.kill_switch.kill_switch import KillSwitch
    from risk.realtime import RealtimeRiskMonitor
    from risk.regulatory.gateway import RegulatoryGateway

    ks = KillSwitch()
    mon = RealtimeRiskMonitor(max_gross_position=10_000.0, kill_switch=ks)
    # AAPL: 50 * 100 = 5,000; MSFT: 10 * 600 = 6,000 -> total 11,000 > 10,000
    assert mon.on_fill("AAPL", 50.0, 100.0) is True
    assert mon.on_fill("MSFT", 10.0, 600.0) is False
    assert mon.tripped is True
    assert ks.active is True

    reg = RegulatoryGateway()
    reg.add_short_locate("SPY", "LOC-1", expiry_hours=24)
    assert "SPY" in reg._short_locates

    em = EmergencyMonitor(EmergencyCriteria(liquidity_horizon_limit_pct=0.10))
    ev = em._check_liquidity_horizon(
        MarketState(
            timestamp=datetime.now(timezone.utc),
            adv=Decimal("1000"),
            current_position=Decimal("-500"),
        )
    )
    assert ev is not None


# ---------------------------------------------------------------------------
# 3. Data, PIT, Calendars & Corporate Actions Regressions
# ---------------------------------------------------------------------------

def test_trading_calendar_dst_awareness():
    from data.tick_pit.trading_calendar import get_calendar

    cal = get_calendar("XNYS")
    # Winter EST (UTC-5): 2026-01-05 14:00 UTC is 09:00 EST (pre-market -> closed)
    assert cal.is_open_at(datetime(2026, 1, 5, 14, 0, tzinfo=timezone.utc)) is False
    # Winter EST: 2026-01-05 20:30 UTC is 15:30 EST (regular -> open)
    assert cal.is_open_at(datetime(2026, 1, 5, 20, 30, tzinfo=timezone.utc)) is True
    # Summer EDT (UTC-4): 2026-07-06 13:45 UTC is 09:45 EDT (open), 20:15 UTC is 16:15 EDT (closed)
    assert cal.is_open_at(datetime(2026, 7, 6, 13, 45, tzinfo=timezone.utc)) is True
    assert cal.is_open_at(datetime(2026, 7, 6, 20, 15, tzinfo=timezone.utc)) is False


def test_global_calendars_all_venues_have_holidays():
    from data.market.global_calendars import GlobalExchangeCalendar

    for venue in ("NYSE", "NASDAQ", "LSE", "XETRA", "FWB", "EURONEXT", "SIX", "TSE",
                  "HKEX", "SSE", "SZSE", "SGX", "TSX", "ASX", "KRX", "DFM", "B3"):
        cal = GlobalExchangeCalendar(venue)
        assert cal.is_holiday(date(2026, 1, 1)), f"{venue} missing 2026-01-01 holiday"
    assert GlobalExchangeCalendar("NSE").is_holiday(date(2026, 1, 26))
    assert GlobalExchangeCalendar("NYSE").is_holiday(date(2025, 1, 9))


def test_triple_barrier_no_bfill_and_quality_tz_aware():
    from data.labels.engine import LabelKind, LabelSpec, triple_barrier
    from data.market.quality import DataQualityChecker

    idx = pd.date_range("2026-01-01", periods=60, freq="D", tz="UTC")
    px1 = pd.Series(100.0 + np.arange(60, dtype=float) * 0.5, index=idx)
    px2 = px1.copy()
    px2.iloc[25:] *= 2.0  # perturb future bars after vol_lookback=20
    tb1 = triple_barrier(px1, LabelSpec(kind=LabelKind.TRIPLE_BARRIER, vol_lookback=20, horizon=5))
    tb2 = triple_barrier(px2, LabelSpec(kind=LabelKind.TRIPLE_BARRIER, vol_lookback=20, horizon=5))
    assert tb1.iloc[:20].isna().all()
    assert tb1.iloc[:20].equals(tb2.iloc[:20])

    df = pd.DataFrame(
        {"open": [100.0, np.nan, 102.0], "high": [101.0, np.nan, 103.0],
         "low": [99.0, np.nan, 101.0], "close": [100.5, np.nan, 102.5], "volume": [1000.0, 1000.0, 1000.0]},
        index=pd.date_range("2026-01-01", periods=3, freq="D", tz="UTC").rename("timestamp"),
    )
    checker = DataQualityChecker()
    rep = checker.check_dataframe(df, "TEST")
    cleaned = checker.clean_dataframe(df, rep)
    assert cleaned["close"].iloc[1] == 100.5  # forward-filled, never bfilled


def test_corporate_action_split_adjustment_direction():
    from data.security_master.corporate_actions import (
        ActionNormalizer,
        CorporateAction,
        CorporateActionType,
    )

    norm = ActionNormalizer()
    aid = uuid4()
    norm.add_action(
        CorporateAction(
            action_id=uuid4(),
            asset_id=aid,
            action_type=CorporateActionType.STOCK_SPLIT,
            ex_date=datetime(2025, 6, 1, tzinfo=timezone.utc),
            split_ratio=Decimal("4"),
        )
    )
    # Pre-split price $400 adjusted forward to post-split basis -> $100
    adj = norm.adjust_price(
        aid,
        Decimal("400"),
        datetime(2025, 5, 1, tzinfo=timezone.utc),
        datetime(2025, 7, 1, tzinfo=timezone.utc),
    )
    assert adj == Decimal("100")


# ---------------------------------------------------------------------------
# 4. Quantitative Models & Math Regressions
# ---------------------------------------------------------------------------

def test_hrp_optimizer_assigns_weights_to_correct_assets():
    from quant.portfolio.optimizer import OptimizationMethod, PortfolioOptimizer

    # Asset A (index 0) is high vol, Asset B (index 1) and C (index 2) are low vol & correlated
    cov = pd.DataFrame(
        [
            [0.25, 0.00, 0.00],
            [0.00, 0.01, 0.008],
            [0.00, 0.008, 0.01],
        ],
        index=["HIGH_VOL", "LOW_VOL_1", "LOW_VOL_2"],
        columns=["HIGH_VOL", "LOW_VOL_1", "LOW_VOL_2"],
    )
    opt = PortfolioOptimizer(method=OptimizationMethod.HIERARCHICAL_RISK_PARITY)
    res = opt.optimize(pd.Series([0.05, 0.05, 0.05], index=cov.index), cov)
    assert abs(float(res.weights.sum()) - 1.0) < 1e-6
    assert res.weights["HIGH_VOL"] < res.weights["LOW_VOL_1"]
    assert res.weights["HIGH_VOL"] < res.weights["LOW_VOL_2"]


def test_linear_forecast_scaler_and_causal_factors_and_cpcv():
    from delta_omega.alpha_risk import cpcv_splits
    from quant.alpha.forecasting import LinearForecastModel
    from quant.factors.full_library import momentum

    rng = np.random.default_rng(42)
    X = pd.DataFrame({"small": rng.normal(0, 1e-4, 100), "large": rng.normal(0, 1e4, 100)})
    y = pd.Series(2.0 * (X["small"] / 1e-4) - 1.0 * (X["large"] / 1e4))
    m = LinearForecastModel(l2_penalty=0.01)
    m.fit(X, y)
    preds = m.predict(X)
    assert np.corrcoef(preds, y)[0, 1] > 0.99

    s1 = pd.Series(100.0 + np.cumsum(rng.normal(0.1, 1.0, 100)))
    s2 = s1.copy()
    s2.iloc[80:] *= 5.0
    assert np.allclose(momentum(s1).values.iloc[:80], momentum(s2).values.iloc[:80])

    splits = list(cpcv_splits(120, n_partitions=6, n_test=2, embargo_pct=0.02))
    assert len(splits) == 15  # C(6,2) including non-contiguous (0, 5)


def test_almgren_chriss_l3_hmm_kalman_vwap_sentiment_uncertainty():
    from quant.portfolio.optimizer import PortfolioOptimizer
    from quant.regime.hmm import HMMParameters, HiddenMarkovModel
    from quant.regime.kalman_filter import KalmanFilter, KalmanParameters
    from quant.risk_engine import RiskEngine
    from quant.sentiment_nlp import SentimentAnalyzer
    from quant.uncertainty.engine import DecisionAction, Forecast, UncertaintyEngine, UncertaintyVector
    from quant.vwap import VWAPCalculator
    from simulation.l3_engine import L3Book, L3Event
    from simulation.market_simulator.market_impact import AlmgrenChrissImpact, ImpactParameters

    # Almgren-Chriss scales sensibly without sqrt(ADV) blow-up
    p_low_adv = ImpactParameters(0.1, 0.2, 0.02, 100_000.0, 5.0)
    p_high_adv = ImpactParameters(0.1, 0.2, 0.02, 100_000_000.0, 5.0)
    e1 = AlmgrenChrissImpact(p_low_adv).calculate_impact("BUY", 1000, 100.0, 0.01)
    e2 = AlmgrenChrissImpact(p_high_adv).calculate_impact("BUY", 1000, 100.0, 0.01)
    assert e1.total_impact_bps == pytest.approx(e2.total_impact_bps)

    # L3Book top() clears cancelled level
    book = L3Book()
    book.apply(L3Event(1, 100, "ADD", "O1", "buy", Decimal("99.5"), Decimal("10")))
    assert book.top()["bid"] == Decimal("99.5")
    book.apply(L3Event(2, 200, "CANCEL", "O1", "buy", Decimal("99.5"), Decimal("10")))
    assert book.top()["bid"] is None

    # HMM Baum-Welch without FrozenInstanceError / underflow
    params = HMMParameters(
        n_states=2,
        n_observations=2,
        initial_distribution=np.array([0.5, 0.5]),
        transition_matrix=np.array([[0.8, 0.2], [0.2, 0.8]]),
        emission_matrix=np.array([[0.7, 0.3], [0.3, 0.7]]),
    )
    hmm = HiddenMarkovModel(params)
    updated = hmm.baum_welch(np.array([0, 0, 1, 1, 0, 1] * 20), max_iter=3)
    assert np.all(np.isfinite(updated.transition_matrix))

    # Kalman RTS smoother
    kf_params = KalmanParameters(
        n_states=2,
        n_observations=2,
        state_transition=np.eye(2),
        control_matrix=np.zeros((2, 1)),
        observation_matrix=np.eye(2),
        process_noise_cov=np.eye(2) * 0.01,
        measurement_noise_cov=np.eye(2) * 0.1,
        initial_state_mean=np.zeros(2),
        initial_state_cov=np.eye(2),
    )
    kf = KalmanFilter(kf_params)
    smoothed = kf.smooth_sequence(np.ones((10, 2)))
    assert len(smoothed) == 10 and np.all(np.isfinite(smoothed[0].state_mean))

    # VWAP true squared deviation
    bars = [
        {"timestamp": f"2026-01-0{i+1}", "open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0, "volume": 1000.0}
        for i in range(5)
    ]
    bars[0]["high"] = 110.0  # typical price differs
    vwap_res = VWAPCalculator().calculate_vwap(bars)
    assert np.isfinite(vwap_res.std_dev) and vwap_res.std_dev > 0

    # SentimentAnalyzer compiles without re.error
    nlp = SentimentAnalyzer()
    assert nlp is not None

    # UncertaintyEngine REDUCE reachable
    eng = UncertaintyEngine(trade_confidence="0.50", reduce_confidence="0.70")
    dec = eng.evaluate(
        Forecast(
            symbol="SPY",
            expected_return=Decimal("0.01"),
            confidence=Decimal("0.60"),
            probability=Decimal("0.60"),
            uncertainty=UncertaintyVector(),
        )
    )
    assert dec.action == DecisionAction.REDUCE

    # RiskEngine flat equity drawdown safe
    dd = RiskEngine().calculate_max_drawdown([100.0, 100.0, 100.0])
    assert dd["max_drawdown"] == 0.0


def test_fix_poss_dup_and_factor_optimizer_units():
    import asyncio
    from execution.fix import codec as C
    from execution.fix.initiator import FixInitiator
    from portfolio.factor_optimizer import NonlinearCosts, objective

    init = FixInitiator("127.0.0.1", 0, "S", "T")
    init.in_seq = 5
    # Stale PossDup (43=Y, seq=3 < in_seq=5) must NOT increment in_seq
    raw = C.build([("35", "0"), ("43", "Y"), ("110", "500")], seq=3, sender="S", target="T")
    asyncio.run(init._process_inbound_message(raw))
    assert init.in_seq == 5

    # Factor optimizer impact_gamma=50 bps must not overpower alpha=0.05 by 10,000x
    costs = NonlinearCosts(tcost_bps=2.0, impact_gamma=50.0, liq_penalty=0.0, conc_penalty=0.0)
    val = objective([0.05], [0.10], [[0.04]], [0.5], costs, risk_aversion=1.0)
    assert val > 0.0
