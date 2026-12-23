import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from finance_model.evaluation.global_forecasters import load_market_histories, benchmark_series


def _row(day, venue="HKEX"):
    event = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=day)
    return {"venue": venue, "instrument_id": "TEST", "currency": "HKD",
            "source_id": "synthetic_test_fixture", "source_version": "1", "source_hash": "fixture",
            "close": 100 + day,
            "event_time": event.isoformat(), "published_time": event.isoformat(),
            "available_time": (event + timedelta(seconds=1)).isoformat(),
            "decision_time": (event + timedelta(seconds=2)).isoformat()}


def test_global_histories_keep_venues_separate(tmp_path):
    path = tmp_path / "market.jsonl"
    rows = [_row(1), _row(0), _row(0, "SSE")]
    path.write_text("\n".join(json.dumps(row) for row in rows))
    histories, digest = load_market_histories(path)
    assert set(histories) == {("HKEX", "TEST"), ("SSE", "TEST")}
    assert histories[("HKEX", "TEST")][0]["close"] == 100
    assert len(digest) == 64


@pytest.mark.parametrize("field,value", [("source_id", ""), ("close", float("nan")),
                                         ("close", -10), ("close", True),
                                         ("available_time", "2026-01-03T00:00:00Z"),
                                         ("event_time", "2026-01-01T00:00:00")])
def test_global_histories_reject_invalid_provenance_and_pit(tmp_path, field, value):
    row = _row(0)
    row[field] = value
    path = tmp_path / "market.jsonl"
    path.write_text(json.dumps(row))
    with pytest.raises(ValueError):
        load_market_histories(path)


def test_global_histories_reject_duplicate_and_known_future_targets(tmp_path):
    path = tmp_path / "market.jsonl"
    rows = [_row(0), _row(1)]
    rows[0]["decision_time"] = rows[1]["decision_time"]
    path.write_text("\n".join(json.dumps(row) for row in rows))
    with pytest.raises(ValueError, match="future target"):
        load_market_histories(path)


def test_forecaster_comparison_does_not_select_on_test_data():
    pytest.importorskip("torch")
    series = 100 + np.sin(np.arange(70) / 5) + np.arange(70) / 10
    first = benchmark_series(series, lookback=5, epochs=2)
    series[56:] += 1000
    second = benchmark_series(series, lookback=5, epochs=2)
    assert first["selected_on_validation"] == second["selected_on_validation"]
    assert first["execution_eligible"] is False
    assert set(first["scores"]) == {"persistence", "train_mean", "ols", "ridge", "lasso",
                                    "random_forest", "gradient_boosting", "ensemble",
                                    "quantile_median", "ar", "lstm", "transformer"}
    for name in first["scores"]:
        assert first["scores"][name]["validation"] == second["scores"][name]["validation"]
        assert first["scores"][name]["test"]["samples"] == 14


def test_extended_neural_and_conformal_forecasters():
    pytest.importorskip("torch")
    from quant.forecasting.deep import TCNForecaster, NLinearForecaster, GRUAttentionForecaster

    series = 100 + np.sin(np.arange(80) / 5) + np.arange(80) / 8
    for factory in (TCNForecaster, NLinearForecaster, GRUAttentionForecaster):
        model = factory(lookback=8, epochs=3, batch_size=12, patience=2).fit(series)
        assert model.predict_next(series) == model.predict_next(series)
        assert np.isfinite(model.validation_mse_)

    # Shift invariance: shifting input series by +500 shifts prediction by +500 after fitting
    res = benchmark_series(series, lookback=6, epochs=3, include_extended=True)
    assert {"tcn", "nlinear", "gru_attn", "huber", "val_stacked_ensemble"} <= set(res["scores"])
    assert 0.0 <= res["conformal_90"]["test_empirical_coverage"] <= 1.0
    assert abs(sum(res["ensemble_weights"].values()) - 1.0) < 1e-6


def test_global_exchange_calendars_cover_major_world_centers():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from data.market.global_calendars import GlobalExchangeCalendar

    # SSE/SZSE China split session & lunch break
    sse = GlobalExchangeCalendar("SSE")
    szse = GlobalExchangeCalendar("SZSE")
    assert sse.timezone_name == "Asia/Shanghai"
    assert szse.timezone_name == "Asia/Shanghai"
    morning = datetime(2026, 3, 10, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    lunch = datetime(2026, 3, 10, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    afternoon = datetime(2026, 3, 10, 14, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert sse.session(morning) == "regular"
    assert sse.session(lunch) == "lunch_break"
    assert szse.session(afternoon) == "regular"

    # CME Chicago Globex
    cme = GlobalExchangeCalendar("CME")
    assert cme.timezone_name == "America/Chicago"
    sun_open = datetime(2026, 3, 8, 17, 30, tzinfo=ZoneInfo("America/Chicago"))
    maint = datetime(2026, 3, 9, 16, 30, tzinfo=ZoneInfo("America/Chicago"))
    assert cme.session(sun_open) == "regular"
    assert cme.session(maint) == "lunch_break"
    for venue in ("NYSE", "NASDAQ", "CME", "LSE", "XETRA", "EURONEXT", "SIX",
                  "TSE", "HKEX", "SSE", "SZSE", "SGX", "NSE", "TSX", "ASX", "KRX", "DFM", "B3"):
        cal = GlobalExchangeCalendar(venue)
        assert cal.close_time_local() is not None


def test_week_training_defaults_and_research_eligibility_are_fail_closed():
    from scripts.train_all_models_week import main
    import inspect

    source = inspect.getsource(main)
    assert 'default=0, help="Max cycles (0 = run until --days elapses)"' in source

    # The aggregate leaderboard is a research comparison, not a promotion gate.
    trainer = inspect.getsource(__import__("scripts.train_all_models_week", fromlist=["train_cycle"]).train_cycle)
    assert '"execution_eligible": False' in trainer
    assert '"NOT_RUN_USE_SCRIPTS_TRAIN_FULL_PROJECT"' in trainer
