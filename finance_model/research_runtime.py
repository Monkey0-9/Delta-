"""Timestamped research sessions with forecasts recorded before outcome learning.

Timestamp/source fields are caller assertions, not independent source attestation.
There is no broker, order submission or model-promotion interface here.
"""
from __future__ import annotations

from dataclasses import asdict
import copy
from datetime import datetime, timezone
import hashlib
import json
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from finance_model.model_review import review_evidence
from finance_model.unified_engine import UnifiedFinancialEngine


def aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


class TimedInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    event_at: datetime
    published_at: datetime
    available_at: datetime

    @model_validator(mode="after")
    def ordered(self):
        event, published, available = map(aware, (self.event_at, self.published_at, self.available_at))
        if not event <= published <= available:
            raise ValueError("require event_at <= published_at <= available_at")
        return self


class PriceObservation(TimedInput):
    close: float = Field(gt=0)


class MetricObservation(TimedInput):
    name: str = Field(min_length=1)
    value: float
    source: str = Field(min_length=1)


class ResearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    symbol: str = Field(min_length=1)
    source: str = Field(min_length=1)
    provenance: Literal["HISTORICAL", "LIVE", "PAPER", "SYNTHETIC"]
    training_cutoff: datetime
    decision_at: datetime
    target_event_at: datetime
    prices: tuple[PriceObservation, ...] = Field(min_length=1)
    metrics: tuple[MetricObservation, ...] = ()

    @model_validator(mode="after")
    def boundaries(self):
        cutoff, decision, target = map(aware, (self.training_cutoff, self.decision_at, self.target_event_at))
        if not cutoff <= decision < target:
            raise ValueError("require training_cutoff <= decision_at < target_event_at")
        if any(p.available_at > decision for p in (*self.prices, *self.metrics)):
            raise ValueError("input unavailable at decision_at")
        if any(a.event_at >= b.event_at or a.available_at > b.available_at
               for a, b in zip(self.prices, self.prices[1:])):
            raise ValueError("prices require unique chronological events and ordered availability")
        if len({m.name for m in self.metrics}) != len(self.metrics):
            raise ValueError("metric names must be unique")
        if not self.source.strip() or not self.symbol.strip():
            raise ValueError("source and symbol cannot be blank")
        return self

    def training_prices(self) -> tuple[PriceObservation, ...]:
        return tuple(p for p in self.prices if p.available_at <= self.training_cutoff)


def _fingerprint(prices: tuple[PriceObservation, ...]) -> str:
    return hashlib.sha256(json.dumps([p.model_dump(mode="json") for p in prices],
                                     sort_keys=True).encode()).hexdigest()


class ResearchSession:
    """Single-symbol in-process research lifecycle; refits require a new session.

    Pending forecasts survive within this session only. Process-restart outcome
    recovery requires a separately persisted forecast ledger and is not claimed.
    """

    def __init__(self, engine: UnifiedFinancialEngine | None = None):
        self.engine = engine if engine is not None else UnifiedFinancialEngine()
        self._identity = None
        self._training_hash = None
        self._cutoff = None
        self._pending = {}
        self._settled = {}
        self._last_decision = None

    def fit(self, data: ResearchInput) -> dict:
        if self._identity is not None:
            raise ValueError("create a new research session to refit")
        training = data.training_prices()
        result = self.engine.fit([p.close for p in training])
        self._identity = (data.symbol, data.source, data.provenance)
        self._cutoff = data.training_cutoff
        self._training_hash = _fingerprint(training)
        return {**result, "training_cutoff": self._cutoff.isoformat(),
                "training_observations": len(training), "training_hash": self._training_hash}

    def forecast(self, data: ResearchInput) -> dict:
        if self._identity != (data.symbol, data.source, data.provenance):
            raise ValueError("session must be fitted to the same symbol, source and provenance")
        if data.training_cutoff != self._cutoff or _fingerprint(data.training_prices()) != self._training_hash:
            raise ValueError("training history changed; create a new research session")
        if self._last_decision is not None and data.decision_at < self._last_decision:
            raise ValueError("decision cannot precede previously observed session time")
        report = self.engine.analyze(
            data.symbol, [p.close for p in data.prices],
            metrics={m.name: m.value for m in data.metrics}, as_of=data.decision_at,
            include_llm_reviews=False,
        )
        if not report.neural_predictions:
            raise ValueError("no neural predictions available")
        context = report.model_evidence["context"]
        context.update({
            "market_data_temporal_validation": "TIMESTAMP_ORDER_VALIDATED",
            "source_attestation": "CALLER_SUPPLIED_UNVERIFIED",
            "source": data.source, "data_provenance": data.provenance,
            "training_cutoff": self._cutoff.isoformat(),
            "training_hash": self._training_hash,
            "input_hash": _fingerprint(data.prices),
            "latest_available_at": data.prices[-1].available_at.isoformat(),
            "target_event_at": data.target_event_at.isoformat(),
        })
        if data.metrics:
            report.model_evidence["metrics"] = [m.model_dump(mode="json") for m in data.metrics]
        report.llm_reviews = review_evidence(self.engine.llm_gateway, report.model_evidence,
                                             roles=self.engine.review_roles)
        forecast_id = str(uuid4())
        self._pending[forecast_id] = {
            "symbol": data.symbol, "decision_at": data.decision_at,
            "target_event_at": data.target_event_at,
            "predictions": dict(report.neural_predictions),
            "previous": data.prices[-1].close,
            "regime": report.regime_summary["vol_regime"],
        }
        self._last_decision = data.decision_at
        return {"forecast_id": forecast_id, "report": asdict(report)}

    def record_outcome(self, forecast_id: str, outcome: PriceObservation, *, observed_at: datetime) -> dict:
        observed_at = aware(observed_at)
        record = self._pending.get(forecast_id)
        signature = (outcome, observed_at)
        if record is None:
            prior = self._settled.get(forecast_id)
            if prior is not None and prior[0] == signature:
                return dict(prior[1])
            raise ValueError("unknown forecast or conflicting duplicate outcome")
        if (outcome.event_at != record["target_event_at"]
                or not record["decision_at"] < outcome.event_at
                or outcome.available_at > observed_at
                or observed_at < self._last_decision):
            raise ValueError("outcome timing does not match the recorded forecast")
        # Use the stored predictions; never recompute them after seeing the outcome.
        learner = copy.deepcopy(self.engine.learner)
        result = learner.record_forecast_outcome(
            symbol=record["symbol"], predictions=record["predictions"],
            actual=outcome.close, previous=record["previous"],
            regime=record["regime"], decision_id=forecast_id,
        )
        self.engine.learner = learner
        self._last_decision = observed_at
        del self._pending[forecast_id]
        self._settled[forecast_id] = (signature, dict(result))
        return result


def run_research(data: ResearchInput, *, epochs: int = 10, lookback: int = 20,
                 gateway=None) -> dict:
    session = ResearchSession(UnifiedFinancialEngine(
        epochs=epochs, lookback=lookback, llm_gateway=gateway,
    ))
    training = session.fit(data)
    return {"training": training, **session.forecast(data), "execution_eligible": False}
