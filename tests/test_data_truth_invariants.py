from datetime import datetime, date, timedelta, timezone
from dataclasses import replace
from types import SimpleNamespace
import pandas as pd
import pytest
from delta_os.bridge import DeltaBridge
from data.tick_pit.corporate_actions import CorporateAction, CorporateActionHandler, ActionType

NOW = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)

@pytest.fixture
def quote(monkeypatch):
    import delta_os.bridge as module
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(module, 'datetime', Clock)
    frame = pd.DataFrame(dict(open=[100.0]*30, high=[101.0]*30, low=[99.0]*30,
                              close=[100.0]*30, volume=[1000.0]*30),
                         index=pd.date_range(end=NOW, periods=30, freq='min'))
    bridge = DeltaBridge.__new__(DeltaBridge)
    bridge.term = SimpleNamespace(data=SimpleNamespace(quote=lambda symbol: SimpleNamespace(frame=frame, provenance='TIER1')))
    features = SimpleNamespace(**{name: 1.0 for name in ('rsi','macd','macd_signal','bb_upper','bb_middle','bb_lower','atr','vwap')})
    bridge.pipeline = SimpleNamespace(extract_features=lambda *a: features, detect_regime=lambda *a: SimpleNamespace(value='TEST'))
    return bridge, frame

def test_subsecond_future_quote_is_invalid(quote):
    bridge, frame = quote
    frame.index = pd.date_range(end=NOW+timedelta(microseconds=500000), periods=30, freq='min')
    out = bridge.quote('TEST')
    assert out['freshness'] == 'FUTURE_TIMESTAMP_INVALID'
    assert out['data_age_s'] < 0

def test_naive_observation_never_assumes_utc(quote):
    bridge, frame = quote
    frame.index = frame.index.tz_localize(None)
    out = bridge.quote('TEST')
    assert out['freshness'] == 'UNKNOWN_TIMESTAMP'
    assert out['observation_ts'] is None

@pytest.mark.parametrize('ttl', [float('inf'), float('nan'), -1, 0, True, 'bad'])
def test_invalid_ttl_fails_closed(quote, ttl):
    bridge, frame = quote
    out = bridge.quote('TEST', stale_ttl_s=ttl)
    assert out['status'] == 'UNAVAILABLE'

def test_bar_quote_cannot_manufacture_depth(quote):
    bridge, frame = quote
    out = bridge.quote('TEST')
    assert out['depth_bids'] == out['depth_asks'] == []
    assert out['depth_provenance'] == 'UNAVAILABLE'

def action(**kwargs):
    values = dict(action_id='split-1', symbol='TEST', action_type=ActionType.STOCK_SPLIT,
                  announcement_date=date(2024,1,2), ex_date=date(2024,2,1),
                  record_date=date(2024,2,1), split_ratio=2.0)
    values.update(kwargs)
    return CorporateAction(**values)

def test_duplicate_action_does_not_double_adjust():
    h = CorporateActionHandler()
    a = action()
    h.add_action(a)
    h.add_action(a)
    price, _ = h.adjust_price_for_split(100, 'TEST', NOW, price_date=date(2024,1,1))
    assert price == 50

def test_conflicting_action_id_rejected():
    h = CorporateActionHandler()
    h.add_action(action())
    with pytest.raises(ValueError, match='conflict'):
        h.add_action(action(split_ratio=3.0))

def test_late_publication_excluded_from_historical_adjustment():
    h = CorporateActionHandler()
    h.add_action(action(announcement_date=date(2025,1,1)))
    price, _ = h.adjust_price_for_split(100, 'TEST', datetime(2024,3,1,tzinfo=timezone.utc), price_date=date(2024,1,1))
    assert price == 100

@pytest.mark.parametrize('ratio', [0, -1, float('nan'), float('inf')])
def test_invalid_split_ratio_rejected(ratio):
    with pytest.raises(ValueError):
        CorporateActionHandler().add_action(action(split_ratio=ratio))
