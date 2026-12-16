"""Verification tests for institutional market data & factor risk upgrades."""
from __future__ import annotations

import pandas as pd
import pytest

from data.providers.institutional_feed import InstitutionalFeedClient
from research.real_loop.factor_risk import (
    compute_factor_exposures,
    compute_fx_hedges,
    neutralize_factor_weights,
    run_intraday_stress_test,
)
from research.real_loop.market_data import MarketDataUnavailable


def test_institutional_feed_fails_closed_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POLYGON_API_KEY", raising=False)
    monkeypatch.delenv("DATABENTO_API_KEY", raising=False)
    for provider in ("polygon", "databento"):
        client = InstitutionalFeedClient(provider=provider, api_key="")
        with pytest.raises(MarketDataUnavailable):
            client.fetch_last_quote("AAPL")


def test_factor_neutralization_zeroes_exposures() -> None:
    loadings = pd.DataFrame(
        {"Market": [1.0, 1.2, 0.8], "Tech": [1.0, 1.0, 0.0]},
        index=["AAPL", "NVDA", "JPM"],
    )
    weights = {"AAPL": 0.5, "NVDA": 0.3, "JPM": 0.2}
    neut = neutralize_factor_weights(weights, loadings)
    exp = compute_factor_exposures(neut, loadings)
    assert abs(exp["Market"]) < 1e-10
    assert abs(exp["Tech"]) < 1e-10


def test_fx_hedges_and_intraday_stress_test() -> None:
    hedges = compute_fx_hedges(
        {"AAPL": 100_000.0, "SAP": 50_000.0, "7203.T": 2_000_000.0},
        {"AAPL": "USD", "SAP": "EUR", "7203.T": "JPY"},
        base_currency="USD",
        hedge_ratio=1.0,
    )
    assert hedges == {"EUR": -50_000.0, "JPY": -2_000_000.0}

    stress = run_intraday_stress_test(
        {"AAPL": 0.6, "JPM": 0.4},
        {"AAPL": -0.10, "JPM": -0.02},
        max_loss_limit_pct=-0.05,
    )
    assert stress.breached_circuit_breaker is True
    assert stress.worst_asset == "AAPL"
    assert abs(stress.portfolio_pnl_pct - (-0.068)) < 1e-12
