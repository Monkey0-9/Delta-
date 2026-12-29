"""Causal research boundary and delayed-outcome lifecycle regression tests."""
from datetime import datetime, timedelta, timezone
import json

import pytest
from typer.testing import CliRunner

from finance_model.research_runtime import PriceObservation, ResearchInput, ResearchSession
from finance_model.unified_engine import UnifiedFinancialReport


def sample_input():
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    rows = [{"event_at": start + timedelta(days=i),
             "published_at": start + timedelta(days=i, minutes=1),
             "available_at": start + timedelta(days=i, minutes=2),
             "close": 100 + i * .1 + (i % 5) * .2} for i in range(60)]
    return ResearchInput(symbol="TEST", source="explicit-test-fixture", provenance="SYNTHETIC",
                         prices=rows, training_cutoff=start + timedelta(days=44, hours=1),
                         decision_at=start + timedelta(days=59, hours=1),
                         target_event_at=start + timedelta(days=60))


class Learner:
    def __init__(self):
        self.calls = []
    def record_forecast_outcome(self, **kwargs):
        self.calls.append(kwargs)
        return {"observations": len(self.calls)}


class Engine:
    def __init__(self):
        self.learner = Learner()
        self.llm_gateway = None
        self.review_roles = ("quant",)
    def fit(self, closes):
        self.training = list(closes)
        return {"execution_eligible": False}
    def analyze(self, symbol, closes, **kwargs):
        return UnifiedFinancialReport(symbol=symbol, mode="stock_analysis",
            as_of_utc=kwargs["as_of"].isoformat(), neural_predictions={"model": 123.0},
            regime_summary={"vol_regime": "normal"}, model_evidence={"context": {}})


def session():
    engine = Engine()
    s = ResearchSession(engine)
    s.fit(sample_input())
    return s


def test_training_uses_only_available_prefix_and_labels_evidence():
    s = session()
    assert len(s.engine.training) == 45
    result = s.forecast(sample_input())
    context = result["report"]["model_evidence"]["context"]
    assert context["market_data_temporal_validation"] == "TIMESTAMP_ORDER_VALIDATED"
    assert context["source_attestation"] == "CALLER_SUPPLIED_UNVERIFIED"
    assert context["data_provenance"] == "SYNTHETIC"
    assert result["report"]["execution_eligible"] is False


@pytest.mark.parametrize("failure", ["future", "naive", "reversed", "duplicate", "unordered", "nan", "metric_future"])
def test_invalid_input_is_rejected(failure):
    raw = sample_input().model_dump()
    if failure == "future":
        raw["prices"][-1]["available_at"] = raw["target_event_at"]
    elif failure == "naive":
        raw["decision_at"] = raw["decision_at"].replace(tzinfo=None)
    elif failure == "reversed":
        raw["prices"][0]["published_at"] = raw["prices"][0]["event_at"] - timedelta(hours=1)
    elif failure == "duplicate":
        raw["prices"] = (raw["prices"][0], *raw["prices"])
    elif failure == "unordered":
        raw["prices"] = tuple(reversed(raw["prices"]))
    elif failure == "nan":
        raw["prices"][0]["close"] = float("nan")
    else:
        raw["metrics"] = [{"name": "vix", "value": 20, "source": "fixture",
            "event_at": raw["target_event_at"], "published_at": raw["target_event_at"],
            "available_at": raw["target_event_at"]}]
    with pytest.raises(ValueError):
        ResearchInput.model_validate(raw)


def test_training_revision_and_wrong_symbol_cannot_reuse_model():
    s = session()
    for field in ("symbol", "training"):
        raw = sample_input().model_dump()
        if field == "symbol":
            raw["symbol"] = "OTHER"
        else:
            raw["prices"][0]["close"] += 10
        with pytest.raises(ValueError):
            s.forecast(ResearchInput.model_validate(raw))
    with pytest.raises(ValueError, match="new research session"):
        s.fit(sample_input())


def test_outcomes_use_saved_predictions_exactly_once(monkeypatch):
    s = session()
    data = sample_input()
    prediction = s.forecast(data)
    forecast_id = prediction["forecast_id"]
    prediction["report"]["neural_predictions"]["model"] = -999  # caller cannot mutate saved forecast
    monkeypatch.setattr(s.engine, "analyze", lambda *_a, **_k: pytest.fail("forecast recomputed"))
    target = data.target_event_at
    outcome = PriceObservation(close=110, event_at=target, published_at=target, available_at=target)
    with pytest.raises(ValueError, match="timing"):
        s.record_outcome(forecast_id, outcome, observed_at=data.decision_at)
    assert not s.engine.learner.calls
    result = s.record_outcome(forecast_id, outcome, observed_at=target)
    assert s.engine.learner.calls[0]["predictions"] == {"model": 123.0}
    assert s.record_outcome(forecast_id, outcome, observed_at=target) == result
    assert len(s.engine.learner.calls) == 1
    with pytest.raises(ValueError, match="conflicting"):
        s.record_outcome(forecast_id, outcome.model_copy(update={"close": 111}), observed_at=target)
    with pytest.raises(ValueError, match="precede"):
        s.forecast(data)


def test_real_neural_ncm_workflow_and_cli(tmp_path):
    from apps.cli.main import app
    path = tmp_path / "input.json"
    path.write_text(sample_input().model_dump_json(), encoding="utf-8")
    result = CliRunner().invoke(app, ["model-research", str(path), "--epochs", "1", "--lookback", "4"])
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["training"]["training_observations"] == 45
    assert len(output["report"]["neural_predictions"]) == 5
    assert output["report"]["ncm_conditioning"]["active_regimes"]
    assert all(r["status"] == "UNAVAILABLE" for r in output["report"]["llm_reviews"].values())
    assert output["execution_eligible"] is False


def test_failed_outcome_persistence_does_not_mutate_learning_state(tmp_path, monkeypatch):
    from learning.self_learning import SelfLearningLayer
    import learning.self_learning as learning
    s = session()
    s.engine.learner = SelfLearningLayer(["model"], outcome_ledger_path=tmp_path / "outcomes.db")
    data = sample_input()
    prediction = s.forecast(data)
    target = data.target_event_at
    outcome = PriceObservation(close=110, event_at=target, published_at=target, available_at=target)
    original = learning.append_outcome
    def fail(*_args, **_kwargs):
        raise OSError("test disk failure")
    monkeypatch.setattr(learning, "append_outcome", fail)
    with pytest.raises(OSError):
        s.record_outcome(prediction["forecast_id"], outcome, observed_at=target)
    assert s.engine.learner.summary()["observations_learned"] == 0
    monkeypatch.setattr(learning, "append_outcome", original)
    s.record_outcome(prediction["forecast_id"], outcome, observed_at=target)
    assert s.engine.learner.summary()["observations_learned"] == 1
