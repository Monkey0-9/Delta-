"""Check provider request forwarding and honest historical coverage metadata."""
import json

import pandas as pd

from scripts import build_global_market_dataset as builder


def test_century_request_preserves_actual_coverage_and_modeled_timestamps(tmp_path, monkeypatch):
    calls = []

    class FakeTicker:
        def history(self, **kwargs):
            calls.append(kwargs)
            return pd.DataFrame({"Open": [100., 101.], "High": [102., 103.],
                                 "Low": [99., 100.], "Close": [101., 102.],
                                 "Volume": [1000., 1100.]},
                                index=pd.date_range("2020-01-02", periods=2))

    monkeypatch.setattr(builder.yf, "Ticker", lambda ticker: FakeTicker())
    monkeypatch.setattr(builder, "GLOBAL_UNIVERSE", (("NYSE", "TEST", "TEST", "USD"),))
    target = tmp_path / "history.jsonl"
    manifest = builder.build_global_dataset(target, start="1926-12-21", end="2026-12-21")
    assert calls[0]["start"] == "1926-12-21"
    assert calls[0]["end"] == "2026-12-21"
    assert "period" not in calls[0]
    assert manifest["instruments"]["NYSE:TEST"]["first_date"] == "2020-01-02"
    assert manifest["point_in_time_verified"] is False
    assert manifest["execution_eligible"] is False
    assert json.loads(target.read_text().splitlines()[0])["timestamp_quality"] == "MODELED_NOT_OBSERVED"


def test_negative_price_quarantines_whole_series_instead_of_deleting_crash(tmp_path, monkeypatch):
    class FakeTicker:
        def history(self, **kwargs):
            return pd.DataFrame({"Close": [18.27, -37.63, 10.01]},
                                index=pd.date_range("2020-04-19", periods=3))

    monkeypatch.setattr(builder.yf, "Ticker", lambda ticker: FakeTicker())
    monkeypatch.setattr(builder, "GLOBAL_UNIVERSE", (("CME", "CL=F", "CL=F", "USD"),))
    target = tmp_path / "history.jsonl"
    manifest = builder.build_global_dataset(target)
    assert manifest["instruments"]["CME:CL=F"]["status"] == "QUARANTINED"
    assert manifest["instruments"]["CME:CL=F"]["unsupported_close_rows"] == 1
    assert manifest["total_rows"] == 0
    assert target.read_text() == ""
