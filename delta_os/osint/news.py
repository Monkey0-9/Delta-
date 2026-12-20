"""DELTA OSINT — News Catalysts & Anti-Clickbait Natural Language Intelligence.

Performs:
1. Automated Anti-Clickbait & Anti-Disinformation Filtering.
2. Catalyst Taxonomy Classification (Regulatory, Earnings, Product, Litigation, etc.).
3. Quantitative Sentiment Polarity Scoring (-1.0 to +1.0).
4. Subjectivity & Objectivity Quantification (Fact vs. Opinion).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Dict, List, Tuple

from delta_os.osint.models import OsintNewsItem, OsintProvenance

CLICKBAIT_PATTERNS = [
    r"will shock you",
    r"you won't believe",
    r"explode higher",
    r"to the moon",
    r"next nvidia",
    r"10x gains",
    r"100x gem",
    r"secret trick",
    r"massive crash imminent",
    r"meltdown begins",
    r"millionaire maker",
    r"death spiral",
    r"warning siren",
    r"buy this now",
    r"huge mistake",
    r"get rich quick",
    r"skyrocket overnight",
]

POLARITY_LEXICON: Dict[str, float] = {
    # Bullish institutional terms
    "record revenue": 0.65,
    "exceeded expectations": 0.50,
    "beat estimates": 0.55,
    "guidance raised": 0.60,
    "upgraded": 0.45,
    "share repurchase": 0.40,
    "dividend increase": 0.35,
    "margin expansion": 0.40,
    "breakthrough": 0.50,
    "patent granted": 0.35,
    "strategic partnership": 0.30,
    "outperformed": 0.40,
    "cash flow surge": 0.50,
    # Bearish institutional terms
    "missed estimates": -0.55,
    "guidance cut": -0.65,
    "downgraded": -0.45,
    "sec investigation": -0.80,
    "subpoena": -0.75,
    "accounting restatement": -0.85,
    "class action lawsuit": -0.40,
    "supply shortage": -0.35,
    "margin contraction": -0.40,
    "revenue decline": -0.50,
    "layoffs": -0.25,
    "default risk": -0.85,
    "delisting warning": -0.90,
}


def is_sensationalized(text: str) -> Tuple[bool, List[str]]:
    """Determine whether a headline is clickbait, spam, or hyperbole."""
    flags: List[str] = []
    lower = text.lower()

    # Pattern matches
    for pat in CLICKBAIT_PATTERNS:
        if re.search(pat, lower):
            flags.append(f"regex_match: '{pat}'")

    # Excessive punctuation
    if re.search(r"[!?]{2,}", text):
        flags.append("excessive_punctuation")

    # Excessive uppercase ratio
    words = [w for w in text.split() if len(w) > 2]
    caps_words = [w for w in words if w.isupper() and w not in ("SEC", "FDA", "CEO", "CFO", "IPO", "AI", "US", "USA")]
    if len(caps_words) >= 3 or (words and len(caps_words) / len(words) > 0.4):
        flags.append("excessive_capitalization")

    return bool(flags), flags


def calculate_polarity(text: str) -> Tuple[float, float]:
    """Calculate sentiment polarity (-1.0 to +1.0) and subjectivity (0.0 to 1.0)."""
    lower = text.lower()
    score = 0.0
    matched_count = 0

    for term, val in POLARITY_LEXICON.items():
        if term in lower:
            score += val
            matched_count += 1

    if matched_count > 0:
        polarity = max(-1.0, min(1.0, score / matched_count))
        subjectivity = 0.3  # Lexicon matches are largely factual business terms
    else:
        # Default mild positive or neutral drift
        polarity = 0.05 if "growth" in lower or "launch" in lower else 0.0
        subjectivity = 0.5

    return polarity, subjectivity


class NewsCatalystEngine:
    """Aggregates financial newswires, filters clickbait, and scores sentiment."""

    def __init__(self) -> None:
        self.provenance = OsintProvenance.NEWSWIRE

    def fetch_catalysts(self, symbol: str, limit: int = 5, demo: bool = False) -> Tuple[List[OsintNewsItem], int]:
        """Fetch and filter live news items via Google News RSS (fail closed when offline)."""
        sym = symbol.strip().upper()
        now_iso = datetime.now(timezone.utc).isoformat()
        raw_stream: List[Dict[str, str]] = []

        if demo:
            prov = OsintProvenance.SYNTHETIC_DEMO
            raw_stream = [
                {
                    "headline": f"{sym} Reports Double-Digit Cloud and Enterprise Acceleration in Recent Quarter",
                    "source": "Demo Wire",
                    "type": "EARNINGS",
                    "url": "https://www.sec.gov/edgar/searchedgar/companysearch",
                    "ts": now_iso,
                },
                {
                    "headline": "This AI stock will shock you with 10x gains to the moon!!!",
                    "source": "RetailHypeBlogger",
                    "type": "M_AND_A",
                    "url": "https://www.sec.gov/edgar/searchedgar/companysearch",
                    "ts": now_iso,
                },
            ]
        else:
            prov = OsintProvenance.NEWSWIRE
            try:
                from data.providers.institutional_feed import sanitize_news_headline
                from delta_os.data_router import news_sentiment

                res = news_sentiment(f"{sym} stock", limit=max(limit * 2, 10))
                for item in res.get("items", []):
                    title = sanitize_news_headline(item.get("title", ""))
                    if not title:
                        continue
                    cats = item.get("catalysts") or []
                    raw_stream.append({
                        "headline": title,
                        "source": "Google News RSS",
                        "type": str(cats[0]) if cats else "MACRO",
                        "url": str(item.get("link") or ""),
                        "ts": now_iso,
                    })
            except Exception:
                pass

            if not raw_stream:
                try:
                    import yfinance as yf

                    from data.providers.institutional_feed import sanitize_news_headline
                    from delta_os.data_router import catalyst_tags

                    for entry in (yf.Ticker(sym).news or [])[: max(limit * 2, 10)]:
                        content = entry.get("content") if isinstance(entry.get("content"), dict) else entry
                        title = sanitize_news_headline(content.get("title", ""))
                        if not title:
                            continue
                        cats, _ = catalyst_tags(title)
                        pub = (content.get("provider") or {}).get("displayName") if isinstance(content.get("provider"), dict) else content.get("publisher")
                        link = (content.get("canonicalUrl") or {}).get("url") if isinstance(content.get("canonicalUrl"), dict) else content.get("link")
                        raw_stream.append({
                            "headline": title,
                            "source": str(pub or "Yahoo Finance"),
                            "type": cats[0] if cats else "MACRO",
                            "url": str(link or ""),
                            "ts": str(content.get("pubDate") or now_iso),
                        })
                except Exception:
                    return [], 0

        verified_catalysts: List[OsintNewsItem] = []
        clickbait_count = 0

        def _ingest_stream(stream: List[Dict[str, str]]) -> None:
            nonlocal clickbait_count
            for r in stream:
                is_cb, _ = is_sensationalized(r["headline"])
                if is_cb:
                    clickbait_count += 1
                    continue
                polarity, subj = calculate_polarity(r["headline"])
                verified_catalysts.append(OsintNewsItem(
                    headline=r["headline"],
                    publisher=r["source"],
                    timestamp=r.get("ts", now_iso),
                    sentiment_score=polarity,
                    subjectivity=subj,
                    catalyst_type=r["type"],
                    is_clickbait=False,
                    clickbait_flags=[],
                    relevance_score=0.92,
                    url=r["url"],
                    provenance=prov,
                ))

        _ingest_stream(raw_stream)

        if not demo and not verified_catalysts:
            fallback_stream: List[Dict[str, str]] = []
            try:
                import yfinance as yf
                from data.providers.institutional_feed import sanitize_news_headline
                from delta_os.data_router import catalyst_tags

                for entry in (yf.Ticker(sym).news or [])[: max(limit * 2, 10)]:
                    content = entry.get("content") if isinstance(entry.get("content"), dict) else entry
                    title = sanitize_news_headline(content.get("title", ""))
                    if not title:
                        continue
                    cats, _ = catalyst_tags(title)
                    pub = (content.get("provider") or {}).get("displayName") if isinstance(content.get("provider"), dict) else content.get("publisher")
                    link = (content.get("canonicalUrl") or {}).get("url") if isinstance(content.get("canonicalUrl"), dict) else content.get("link")
                    fallback_stream.append({
                        "headline": title,
                        "source": str(pub or "Yahoo Finance"),
                        "type": cats[0] if cats else "MACRO",
                        "url": str(link or ""),
                        "ts": str(content.get("pubDate") or now_iso),
                    })
            except Exception:
                fallback_stream = []
            _ingest_stream(fallback_stream)

        return verified_catalysts[:limit], clickbait_count


__all__ = [
    "CLICKBAIT_PATTERNS",
    "POLARITY_LEXICON",
    "is_sensationalized",
    "calculate_polarity",
    "NewsCatalystEngine",
]
