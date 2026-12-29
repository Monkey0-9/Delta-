"""DELTA OS — Unified Self-Learning Financial Intelligence Engine.

Connects ALL core quantitative and AI pillars behind one fail-closed interface:
  1. All 5 Neural Sequence Forecasters (LSTM, Transformer, TCN, NLinear, GRU+Attention)
  2. All 4 Probabilistic Regime & Jump World Models (Gaussian HMM, Student-t HMM,
     Statistical Jump Model, Merton Jump-Diffusion)
  3. Point-in-Time Market News Sentiment Engine (credibility tiers, injection quarantine,
     half-life decay, contradiction detection, lookahead rejection)
  4. Next-Concept Modeling (NCM 42-regime discrete ontology)
  5. Financial Reasoner & Kernel Math Verifier (BSM/Greeks, Kelly, VaR/CVaR audit)
  6. Gated Self-Learning Layer (regime-conditioned Hedge weights, drift detection,
     gated online fine-tuning, ClosedLoopLedger + optional SHA-256 outcome ledger)

Supports modes: `trading`, `investment`, `stock_analysis`, `market_news`, `derivatives_risk`.

NON-NEGOTIABLE INVARIANT:
Strictly analytical (`execution_eligible = False`). Zero direct order authority.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

import numpy as np

from ai.gateway import CanonicalGateway
from finance_model.model_review import REVIEW_ROLES, review_evidence

from data.news.sentiment_engine import AssetSentimentSnapshot, NewsSentimentEngine
from data.news.trust import NewsItem
from finance_model.authority import refuse_llm_order
from finance_model.financial_reasoner import (
    FinancialMathVerifier,
    FinancialReasoner,
    FinancialReasoningResult,
    TextVerificationReport,
)
from finance_model.ncm.contracts import NCMConditioningContext, NCMGenerationRequest
from finance_model.ncm.engine import NextConceptModel
from learning.self_learning import SelfLearningLayer
from quant.forecasting.deep import (
    GRUAttentionForecaster,
    LSTMForecaster,
    NLinearForecaster,
    TCNForecaster,
    TransformerForecaster,
)
from world_model.probabilistic_world import (
    MarkovSwitchingModel,
    MertonJumpDiffusion,
    StatisticalJumpModel,
    StudentTHMM,
)
from quant.regime.changepoint import BayesianOnlineChangePointDetector


VALID_MODES = ("trading", "investment", "stock_analysis", "market_news", "derivatives_risk")


@dataclass
class UnifiedFinancialReport:
    symbol: str
    mode: str
    as_of_utc: str
    neural_predictions: Dict[str, float] = field(default_factory=dict)
    ensemble_prediction: Optional[float] = None
    expected_return_pct: Optional[float] = None
    direction_signal: str = "UNAVAILABLE"
    model_weights: Dict[str, float] = field(default_factory=dict)
    regime_summary: Dict[str, Any] = field(default_factory=dict)
    jump_risk: Dict[str, Any] = field(default_factory=dict)
    news_sentiment: Optional[Dict[str, Any]] = None
    ncm_conditioning: Optional[Dict[str, Any]] = None
    reasoning_thesis: Optional[str] = None
    math_verification: Optional[Dict[str, Any]] = None
    self_learning_status: Dict[str, Any] = field(default_factory=dict)
    llm_reviews: Dict[str, Any] = field(default_factory=dict)
    model_evidence: Dict[str, Any] = field(default_factory=dict)
    execution_eligible: bool = False
    provenance_badge: str = "UNIFIED_NEURAL_NCM_SELF_LEARNING"


class UnifiedFinancialEngine:
    """Master financial intelligence engine wiring Neural Nets + World Models + News + NCM + Self-Learning."""

    def __init__(
        self,
        *,
        lookback: int = 20,
        epochs: int = 10,
        seed: int = 7,
        device: str = "cpu",
        jump_penalty: float = 25.0,
        outcome_ledger_path: str | Path | None = None,
        llm_gateway: CanonicalGateway | None = None,
        review_roles: Sequence[str] = REVIEW_ROLES,
    ) -> None:
        self.lookback = int(lookback)
        self.epochs = int(epochs)
        self.seed = int(seed)
        self.device = device
        self.jump_penalty = float(jump_penalty)
        self.execution_eligible: bool = False
        self.llm_gateway = llm_gateway
        self.review_roles = tuple(review_roles)
        # Validate configuration without invoking a provider.
        review_evidence(None, {}, roles=self.review_roles)

        # 1. All 5 Neural Sequence Architectures
        self.neural_models: dict[str, Any] = {
            "lstm": LSTMForecaster(lookback=self.lookback, epochs=self.epochs, seed=self.seed, loss_type="huber", device=device),
            "transformer": TransformerForecaster(lookback=self.lookback, epochs=self.epochs, seed=self.seed, loss_type="huber", device=device),
            "tcn": TCNForecaster(lookback=self.lookback, epochs=self.epochs, seed=self.seed, loss_type="huber", device=device),
            "nlinear": NLinearForecaster(lookback=self.lookback, epochs=self.epochs, seed=self.seed, loss_type="huber", device=device),
            "gru_attn": GRUAttentionForecaster(lookback=self.lookback, epochs=self.epochs, seed=self.seed, loss_type="huber", device=device),
        }

        # 2. All 4 Institutional Regime & Jump World Models
        self.gaussian_hmm = MarkovSwitchingModel(n_states=3, seed=self.seed)
        self.student_t_hmm = StudentTHMM(n_states=3, df=5.0, seed=self.seed)
        self.jump_model = StatisticalJumpModel(n_states=3, jump_penalty=self.jump_penalty)
        self.jump_diffusion = MertonJumpDiffusion()
        self.bocpd = BayesianOnlineChangePointDetector()

        # 3. PIT News Sentiment Engine
        self.news_engine = NewsSentimentEngine()

        # 4. NCM + Financial Reasoner + Math Verifier
        self.ncm = NextConceptModel()
        self.reasoner = FinancialReasoner()
        self.math_verifier = FinancialMathVerifier()

        # 5. Gated Self-Learning Layer
        self.learner = SelfLearningLayer(
            list(self.neural_models.keys()),
            outcome_ledger_path=outcome_ledger_path,
        )

        self._fitted: bool = False
        self._last_regime_label: str = "normal"

    def fit(self, closes: Sequence[float], *, val_frac: float = 0.2) -> dict[str, Any]:
        """Fit all 5 neural networks, all 4 regime/jump models, and seed self-learning weights."""
        arr = np.asarray(closes, dtype=np.float64)
        if arr.ndim != 1 or len(arr) <= self.lookback + 12 or not np.isfinite(arr).all() or np.any(arr <= 0):
            raise ValueError("closes must be a finite positive 1D series longer than lookback + 12")

        val_mses: dict[str, float] = {}
        for name, model in self.neural_models.items():
            model.fit(arr, val_frac=val_frac)
            val_mses[name] = float(getattr(model, "validation_mse_", float("inf")))

        rets = np.diff(np.log(arr)).tolist()
        self.gaussian_hmm.fit(rets, iters=15)
        self.student_t_hmm.fit(rets, iters=20)
        self.jump_model.fit(rets, iters=15)
        self.jump_diffusion.fit(rets, iters=20)

        seeded_weights = self.learner.seed_weights_from_validation(val_mses)
        self._fitted = True
        self._last_regime_label = self._classify_vol_regime(rets)
        return {
            "neural_validation_mses": val_mses,
            "seeded_weights": seeded_weights,
            "initial_regime": self._last_regime_label,
            "merton_jump_intensity": round(self.jump_diffusion.jump_intensity, 4),
            "execution_eligible": False,
        }

    def _classify_vol_regime(self, rets: Sequence[float]) -> str:
        if not rets:
            return "normal"
        probs = self.student_t_hmm.filter(list(rets))[-1]
        state_idx = int(np.argmax(probs))
        order = np.argsort(self.student_t_hmm.scales).tolist()
        rank = order.index(state_idx)
        return ("low_vol", "normal", "high_vol")[min(rank, 2)]

    def predict_and_learn(
        self,
        recent_closes: Sequence[float],
        *,
        symbol: str = "ASSET",
        actual_next: float | None = None,
        auto_adapt_series: Sequence[float] | None = None,
    ) -> dict[str, Any]:
        """Generate self-learned ensemble forecast; if actual_next is provided, learn online."""
        if not self._fitted:
            raise ValueError("UnifiedFinancialEngine must be fitted before predict_and_learn")
        arr = np.asarray(recent_closes, dtype=np.float64)
        if (arr.ndim != 1 or len(arr) < self.lookback + 1
                or not np.isfinite(arr).all() or np.any(arr <= 0)):
            raise ValueError("recent_closes must be finite positive 1D data with at least lookback + 1 observations")
        if actual_next is not None and (not math.isfinite(actual_next) or actual_next <= 0):
            raise ValueError("actual_next must be finite and positive")

        rets = np.diff(np.log(arr)).tolist()
        regime = self._classify_vol_regime(rets)
        self._last_regime_label = regime
        weights = self.learner.get_weights(regime)

        preds = {name: float(model.predict_next(arr)) for name, model in self.neural_models.items()}
        if any(not math.isfinite(value) or value <= 0 for value in preds.values()):
            raise ValueError("neural predictions must be finite and positive")
        ensemble_pred = sum(weights[name] * preds[name] for name in preds)
        last_px = float(arr[-1])
        exp_ret = (ensemble_pred - last_px) / max(last_px, 1e-9)
        last_ret = rets[-1]
        jump_prob = self.jump_diffusion.jump_probability(last_ret)

        result: dict[str, Any] = {
            "symbol": symbol,
            "regime": regime,
            "predictions": preds,
            "weights": weights,
            "ensemble_prediction": ensemble_pred,
            "expected_return_pct": round(exp_ret * 100.0, 4),
            "jump_probability": round(jump_prob, 4),
            "execution_eligible": False,
        }

        if actual_next is not None:
            result["learning_update"] = self.learner.record_forecast_outcome(
                symbol=symbol,
                predictions=preds,
                actual=float(actual_next),
                previous=last_px,
                regime=regime,
            )
            if auto_adapt_series is not None:
                adapt_recs = self.learner.maybe_adapt_models(
                    self.neural_models,
                    np.asarray(auto_adapt_series, dtype=np.float64),
                    regime=regime,
                )
                result["adaptations"] = [
                    {"model": r.model_name, "promoted": r.promoted, "reason": r.reason}
                    for r in adapt_recs
                ]
        return result

    def analyze_news(
        self,
        symbol: str,
        articles: Sequence[NewsItem],
        as_of: datetime,
    ) -> AssetSentimentSnapshot:
        """Score market news under strict Point-in-Time anti-lookahead rules."""
        _, snapshot = self.news_engine.evaluate_articles(symbol, articles, as_of)
        return snapshot

    def verify_financial_math(self, text: str) -> TextVerificationReport:
        """Verify and auto-rectify financial math claims (BSM, Kelly, VaR/CVaR)."""
        return self.math_verifier.parse_and_verify_text(text)

    def analyze(
        self,
        symbol: str,
        closes: Sequence[float] | None = None,
        *,
        mode: str = "stock_analysis",
        news: Sequence[NewsItem] | None = None,
        macro_context: str = "",
        metrics: Mapping[str, float] | None = None,
        as_of: datetime | None = None,
        include_llm_reviews: bool = True,
    ) -> UnifiedFinancialReport:
        """Unified entrypoint for trading, investment, stock_analysis, market_news, derivatives_risk."""
        if mode not in VALID_MODES:
            raise ValueError(f"mode must be one of {VALID_MODES}")
        refuse_llm_order(f"{symbol} {macro_context}")
        as_of_dt = as_of or datetime.now(timezone.utc)
        if as_of_dt.tzinfo is None or as_of_dt.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        as_of_dt = as_of_dt.astimezone(timezone.utc)
        as_of_iso = as_of_dt.isoformat()

        report = UnifiedFinancialReport(
            symbol=symbol,
            mode=mode,
            as_of_utc=as_of_iso,
            self_learning_status=self.learner.summary(),
            execution_eligible=False,
        )

        # 1. Neural + Regime + Jump signals (when price series supplied and engine fitted)
        if closes is not None and self._fitted and len(closes) >= self.lookback + 1:
            pred_info = self.predict_and_learn(closes, symbol=symbol)
            report.neural_predictions = pred_info["predictions"]
            report.ensemble_prediction = pred_info["ensemble_prediction"]
            report.expected_return_pct = pred_info["expected_return_pct"]
            report.model_weights = pred_info["weights"]
            if pred_info["expected_return_pct"] > 0.05:
                report.direction_signal = "BULLISH_BIAS"
            elif pred_info["expected_return_pct"] < -0.05:
                report.direction_signal = "BEARISH_BIAS"
            else:
                report.direction_signal = "NEUTRAL"

            rets = np.diff(np.log(np.asarray(closes, dtype=np.float64))).tolist()
            t_probs = self.student_t_hmm.filter(rets)[-1]
            sjm_labels = self.jump_model.predict_online(rets)
            ret_arr = np.asarray(rets, dtype=np.float64)
            ret_sd = max(float(np.std(ret_arr)), 1e-6)
            bocpd_res = self.bocpd.detect((ret_arr - float(np.mean(ret_arr))) / ret_sd)
            report.regime_summary = {
                "vol_regime": pred_info["regime"],
                "student_t_probs": [round(float(p), 4) for p in t_probs],
                "gaussian_stationary": [round(float(p), 4) for p in self.gaussian_hmm.stationary()],
                "sjm_current_state": int(sjm_labels[-1]),
                "sjm_total_jumps": sum(1 for i in range(1, len(sjm_labels)) if sjm_labels[i] != sjm_labels[i - 1]),
                "bocpd_changepoint_prob": round(float(bocpd_res.changepoint_probs[-1]), 4),
                "bocpd_expected_run_length": round(float(bocpd_res.expected_run_lengths[-1]), 2),
            }
            report.jump_risk = {
                "last_bar_jump_probability": pred_info["jump_probability"],
                "merton_jump_intensity": round(self.jump_diffusion.jump_intensity, 4),
                "merton_jump_mean": round(self.jump_diffusion.jump_mean, 5),
                "merton_jump_vol": round(self.jump_diffusion.jump_vol, 5),
                "elevated_tail_risk": pred_info["jump_probability"] >= 0.35,
            }

        # 2. PIT Market News Sentiment
        headlines: list[str] = []
        if news:
            scored, snap = self.news_engine.evaluate_articles(symbol, news, as_of_dt)
            report.news_sentiment = {
                "aggregated_sentiment": snap.aggregated_sentiment,
                "confidence": snap.confidence,
                "dispersion": snap.dispersion,
                "contradiction_detected": snap.contradiction_detected,
                "status": snap.status,
                "articles_evaluated": snap.articles_evaluated,
                "articles_quarantined": snap.articles_quarantined,
                "provenance": snap.provenance,
            }
            headlines = [item.headline for item in scored if not item.quarantined]

        # 3. NCM Conditioning + Kernel-Verified Financial Reasoning
        quant_metrics = dict(metrics or {})
        if any(not math.isfinite(value) for value in quant_metrics.values()):
            raise ValueError("metrics must be finite")
        ncm_req = NCMGenerationRequest(
            symbol=symbol,
            macro_context=macro_context,
            news_headlines=headlines[:10],
            quant_metrics=quant_metrics,
        )
        ncm_ctx: NCMConditioningContext = self.ncm.generate_llm_conditioning(ncm_req)
        report.ncm_conditioning = {
            "active_regimes": ncm_ctx.active_regimes,
            "forecast_trajectory": ncm_ctx.forecast_trajectory,
            "systemic_entropy": ncm_ctx.systemic_entropy,
            "volatility_regime": ncm_ctx.volatility_regime,
            "invalidating_conditions": ncm_ctx.invalidating_conditions,
        }

        query = f"[{mode.upper()}] {macro_context or f'Institutional {mode} assessment for {symbol}.'}"
        reason_res: FinancialReasoningResult = self.reasoner.reason(
            symbol=symbol,
            query=query,
            ncm_context=ncm_ctx,
            as_of_timestamp=as_of_dt,
        )
        report.reasoning_thesis = reason_res.synthesized_thesis
        report.math_verification = {
            "total_math_claims_detected": reason_res.math_verification_report.total_math_claims_detected,
            "discrepancies_rectified": reason_res.math_verification_report.discrepancies_rectified,
            "provenance": reason_res.math_verification_report.provenance,
        }
        report.model_evidence = {
            "context": {"symbol": symbol, "mode": mode, "as_of_utc": as_of_iso,
                        "provenance": "CALLER_SUPPLIED_RESEARCH_INPUTS",
                        "market_data_temporal_validation": "UNAVAILABLE",
                        "production_validation": "UNAVAILABLE"},
            "ncm": {"provenance": "NCM_EXPERIMENTAL", **report.ncm_conditioning},
        }
        if report.neural_predictions:
            report.model_evidence["forecast"] = {
                "provenance": "NEURAL_RESEARCH_ONLY",
                "predictions": report.neural_predictions,
                "weights": report.model_weights,
                "ensemble_prediction": report.ensemble_prediction,
                "expected_return_pct": report.expected_return_pct,
            }
            report.model_evidence["regime"] = report.regime_summary
            report.model_evidence["jump_risk"] = report.jump_risk
        if report.news_sentiment is not None:
            report.model_evidence["news"] = report.news_sentiment
        if include_llm_reviews:
            report.llm_reviews = review_evidence(
                self.llm_gateway, report.model_evidence, roles=self.review_roles,
            )
        return report


__all__ = ["VALID_MODES", "UnifiedFinancialEngine", "UnifiedFinancialReport"]
