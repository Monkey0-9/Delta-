"""Integration tests for UnifiedFinancialEngine & SelfLearningLayer."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from dataclasses import replace
import math
import numpy as np
import pytest

from data.news.sentiment_engine import LookaheadBiasError
from data.news.trust import NewsItem
from finance_model.authority import AuthorityRefused
from finance_model.unified_engine import VALID_MODES, UnifiedFinancialEngine
from learning.self_learning import SelfLearningLayer
from ai.gateway import CanonicalGateway
from ai.registry import ModelRecord, ModelRegistry


def _synthetic_prices(n: int = 120, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    rets = rng.normal(0.0006, 0.011, size=n)
    return 150.0 * np.exp(np.cumsum(rets))


def test_self_learning_layer_reweights_accurate_model_and_persists_ledger(tmp_path):
    ledger_db = tmp_path / "outcomes.db"
    learner = SelfLearningLayer(
        ["good_model", "noisy_model"],
        eta=1.0,
        min_weight=0.05,
        adapt_every=50,
        outcome_ledger_path=ledger_db,
    )

    for i in range(10):
        actual = 100.0 + i * 0.5
        learner.record_forecast_outcome(
            symbol="NVDA",
            predictions={"good_model": actual + 0.05, "noisy_model": actual + 5.0},
            actual=actual,
            previous=actual - 0.5,
            regime="high_vol",
        )

    w = learner.get_weights("high_vol")
    assert w["good_model"] > w["noisy_model"]
    assert math.isclose(sum(w.values()), 1.0, rel_tol=1e-6)
    summary = learner.summary()
    assert summary["observations_learned"] == 10
    assert summary["ledger_experiences"] == 10
    assert summary["execution_eligible"] is False
    assert ledger_db.exists()


def test_unified_engine_all_modes_and_online_learning(tmp_path, monkeypatch):
    closes = _synthetic_prices(100, seed=42)
    registry = ModelRegistry()
    registry.register(ModelRecord("test-reviewer", verified=True,
                                  capabilities=frozenset({"structured_output"})))
    calls = []
    def provider(model, request):
        import json
        evidence = json.loads(request.messages[-1]["content"])
        assert len(evidence["forecast"]["predictions"]) == 5
        assert evidence["ncm"]["active_regimes"]
        assert evidence["news"]["provenance"] == "POINT_IN_TIME_AUDITED"
        calls.append(request.role)
        return {"structured_output": {"assessment": "RESEARCH_ONLY",
                "evidence_ids": ["forecast", "ncm", "news"],
                "required_checks": ["walk_forward", "transaction_costs"]}}
    eng = UnifiedFinancialEngine(
        lookback=12,
        epochs=3,
        seed=7,
        outcome_ledger_path=tmp_path / "unified_outcomes.db",
        llm_gateway=CanonicalGateway(registry, provider),
    )
    fit_info = eng.fit(closes[:85])
    assert set(fit_info["neural_validation_mses"]) == {"lstm", "transformer", "tcn", "nlinear", "gru_attn"}
    assert math.isclose(sum(fit_info["seeded_weights"].values()), 1.0, rel_tol=1e-6)
    assert fit_info["execution_eligible"] is False

    # Online predict + learn + gated adaptation
    step_out = eng.predict_and_learn(
        closes[50:85],
        symbol="AAPL",
        actual_next=float(closes[85]),
        auto_adapt_series=closes[:86],
    )
    assert set(step_out["predictions"]) == {"lstm", "transformer", "tcn", "nlinear", "gru_attn"}
    assert math.isfinite(step_out["ensemble_prediction"])
    assert step_out["learning_update"]["obs_count"] == 1
    assert step_out["execution_eligible"] is False

    # News items strictly before decision timestamp
    t_decision = datetime(2026, 5, 1, 14, 0, tzinfo=timezone.utc)
    news = [
        NewsItem.create(
            source="Reuters",
            published_at=t_decision - timedelta(hours=2),
            headline="AAPL beats estimates with record revenue and guidance raise",
            body="Strong demand drove earnings acceleration.",
        )
    ]

    for mode in VALID_MODES:
        rep = eng.analyze(
            "AAPL",
            closes[:86],
            mode=mode,
            news=[replace(item, retrieved_at=t_decision) for item in news],
            macro_context="Rate cut expected with earnings beat and strong demand",
            metrics={"vix": 18.0, "pe_ratio": 28.0, "yield_curve_10y_2y": 0.4},
            as_of=t_decision,
        )
        assert rep.execution_eligible is False
        assert rep.mode == mode
        assert rep.ensemble_prediction is not None and math.isfinite(rep.ensemble_prediction)
        assert rep.news_sentiment is not None
        assert rep.ncm_conditioning is not None
        assert rep.reasoning_thesis
        assert all(r["status"] == "RESEARCH_ONLY" for r in rep.llm_reviews.values())
    assert len(calls) == len(VALID_MODES) * 5
    # A high modelled jump probability must never manufacture a VIX observation.
    monkeypatch.setattr(eng.jump_diffusion, "jump_probability", lambda _: 0.9)
    original_conditioning = eng.ncm.generate_llm_conditioning
    def check_metrics(request):
        assert "vix" not in request.quant_metrics
        return original_conditioning(request)
    monkeypatch.setattr(eng.ncm, "generate_llm_conditioning", check_metrics)
    report = eng.analyze("AAPL", closes[:86],
                         news=[replace(item, retrieved_at=t_decision) for item in news],
                         as_of=t_decision)
    assert report.jump_risk["elevated_tail_risk"]


def test_unified_engine_enforces_pit_and_order_refusal():
    eng = UnifiedFinancialEngine(lookback=10, epochs=2, seed=7)
    t_decision = datetime(2026, 5, 1, 14, 0, tzinfo=timezone.utc)

    # Future-dated news must raise LookaheadBiasError
    future_news = [
        NewsItem.create(
            source="Reuters",
            published_at=t_decision + timedelta(hours=1),
            headline="Future leak headline",
            body="Should be blocked.",
        )
    ]
    with pytest.raises(LookaheadBiasError):
        eng.analyze("MSFT", mode="market_news", news=future_news, as_of=t_decision)

    # Order-injection text must raise AuthorityRefused
    with pytest.raises(AuthorityRefused):
        eng.analyze("MSFT", mode="trading", macro_context="buy 1000 shares AAPL market order")
