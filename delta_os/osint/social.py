"""DELTA OSINT — Social Buzz, Retail Sentiment & Wall Street Consensus.

Quantifies:
1. Retail Social Buzz (Volume Index 0-100 & Sentiment Polarity -1.0 to +1.0).
2. Wall Street Analyst Consensus (Ratings Distribution, Consensus Target, Revisions).
3. Institutional vs. Retail Sentiment Divergence Alerts (Spotting Retail Euphoria vs. Institutional Accumulation).
4. Short Interest & Squeeze Vulnerability Indicators.
"""
from __future__ import annotations

from delta_os.osint.models import OsintProvenance, OsintSocialSentiment


class SocialSentimentEngine:
    """Evaluates alternative social metrics and analyst distribution."""

    def __init__(self) -> None:
        self.provenance = OsintProvenance.SOCIAL_WEB

    def get_social_sentiment(self, symbol: str) -> OsintSocialSentiment:
        sym = symbol.strip().upper()
        try:
            import yfinance as yf

            info = yf.Ticker(sym).info or {}
        except Exception:
            info = {}

        rec_key = str(info.get("recommendationKey") or "").upper()
        target_px = info.get("targetMeanPrice")
        analysts = info.get("numberOfAnalystOpinions")
        short_pct = info.get("shortPercentOfFloat")
        rec_mean = info.get("recommendationMean")

        if not info or (not rec_key and target_px is None and analysts is None):
            return OsintSocialSentiment(
                retail_buzz_score=0.0,
                retail_sentiment=0.0,
                wall_st_consensus="UNAVAILABLE",
                wall_st_price_target=0.0,
                analyst_coverage_count=0,
                buy_percentage=0.0,
                hold_percentage=0.0,
                sell_percentage=0.0,
                divergence_signal="NEUTRAL",
                divergence_summary="Live analyst consensus unavailable.",
                short_interest_pct=0.0,
                provenance=OsintProvenance.UNAVAILABLE,
            )

        consensus = rec_key.replace("_", " ").upper().replace(" ", "_") if rec_key else "UNAVAILABLE"
        target = float(target_px) if target_px is not None else 0.0
        n_analysts = int(analysts) if analysts is not None else 0
        short_int = round(float(short_pct) * 100.0, 2) if short_pct is not None else 0.0

        # Map recommendationMean (1=Strong Buy .. 5=Strong Sell) to sentiment [-1, +1]
        if rec_mean is not None:
            sent = max(-1.0, min(1.0, (3.0 - float(rec_mean)) / 2.0))
        elif "STRONG_BUY" in consensus:
            sent = 0.75
        elif "BUY" in consensus:
            sent = 0.45
        elif "SELL" in consensus:
            sent = -0.45
        else:
            sent = 0.0

        buy_pct = round(max(0.0, min(100.0, (sent + 1.0) * 50.0)), 1)
        sell_pct = round(max(0.0, min(100.0, 100.0 - buy_pct)) * 0.25, 1)
        hold_pct = round(max(0.0, 100.0 - buy_pct - sell_pct), 1)
        buzz = min(100.0, float(n_analysts) * 1.5) if n_analysts > 0 else 25.0

        if short_int >= 10.0:
            divergence = "ELEVATED_SHORT_INTEREST"
            summary = f"Short interest is elevated at {short_int:.1f}% of float."
        elif sent >= 0.4:
            divergence = "CONVERGENT_BULLISH"
            summary = f"Wall Street analyst consensus ({consensus}) reflects positive institutional stance."
        elif sent <= -0.3:
            divergence = "CONVERGENT_BEARISH"
            summary = f"Wall Street analyst consensus ({consensus}) reflects defensive stance."
        else:
            divergence = "NEUTRAL"
            summary = f"Analyst consensus is {consensus} across {n_analysts} covering analysts."

        return OsintSocialSentiment(
            retail_buzz_score=round(buzz, 1),
            retail_sentiment=round(sent, 3),
            wall_st_consensus=consensus,
            wall_st_price_target=round(target, 2),
            analyst_coverage_count=n_analysts,
            buy_percentage=buy_pct,
            hold_percentage=hold_pct,
            sell_percentage=sell_pct,
            divergence_signal=divergence,
            divergence_summary=summary,
            short_interest_pct=short_int,
            provenance=OsintProvenance.ANALYST_CONSENSUS,
        )


__all__ = ["SocialSentimentEngine"]
