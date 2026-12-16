"""Institutional L2/Tick market data provider adapters (Databento / Polygon.io).

Enforces DELTA's Truth Over Polish and Point-in-Time (PIT) invariants:
- Fails closed with `MarketDataUnavailable` if credentials are missing or upstream fails.
- Never synthesizes fake ticks or bars.
- Preserves nanosecond-precision event, published, and available timestamps.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Literal

import requests

from research.real_loop.market_data import MarketDataUnavailable


@dataclass(frozen=True)
class InstitutionalTick:
    symbol: str
    ts_event_ns: int
    ts_available_ns: int
    bid_px: float
    ask_px: float
    bid_sz: float
    ask_sz: float
    venue: str
    provider: Literal["databento", "polygon"]


class InstitutionalFeedClient:
    """Fail-closed institutional market data client for Databento and Polygon.io."""

    def __init__(
        self,
        provider: Literal["databento", "polygon"] = "polygon",
        api_key: str | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        self.provider = provider
        self.timeout_s = timeout_s
        if api_key is not None:
            self.api_key = api_key.strip()
        elif provider == "databento":
            self.api_key = os.environ.get("DATABENTO_API_KEY", "").strip()
        else:
            self.api_key = os.environ.get("POLYGON_API_KEY", "").strip()

    def _require_key(self) -> str:
        if not self.api_key:
            raise MarketDataUnavailable(
                f"{self.provider.upper()} API key not configured; refusing to synthesize data."
            )
        return self.api_key

    def fetch_last_quote(self, symbol: str) -> InstitutionalTick:
        """Fetch latest L1/L2 top-of-book quote with PIT nanosecond timestamps."""
        key = self._require_key()
        sym = symbol.strip().upper()
        if not sym:
            raise MarketDataUnavailable("Empty symbol")

        if self.provider == "polygon":
            url = f"https://api.polygon.io/v3/quotes/{sym}"
            resp = requests.get(
                url,
                params={"limit": 1, "apiKey": key},
                timeout=self.timeout_s,
            )
            if resp.status_code != 200:
                raise MarketDataUnavailable(
                    f"Polygon HTTP {resp.status_code} for {sym}"
                )
            payload: dict[str, Any] = resp.json()
            results = payload.get("results") or []
            if not results:
                raise MarketDataUnavailable(f"No Polygon quote results for {sym}")
            q = results[0]
            ts_ns = int(q["sip_timestamp"])
            return InstitutionalTick(
                symbol=sym,
                ts_event_ns=ts_ns,
                ts_available_ns=ts_ns,
                bid_px=float(q["bid_price"]),
                ask_px=float(q["ask_price"]),
                bid_sz=float(q["bid_size"]),
                ask_sz=float(q["ask_size"]),
                venue=str(q.get("bid_exchange", "UNKNOWN")),
                provider="polygon",
            )

        # Databento Live/Historical HTTP JSON endpoint
        url = "https://hist.databento.com/v0/timeseries.get_range"
        resp = requests.get(
            url,
            auth=(key, ""),
            params={"dataset": "XNAS.ITCH", "symbols": sym, "schema": "mbp-1", "limit": 1},
            timeout=self.timeout_s,
        )
        if resp.status_code != 200:
            raise MarketDataUnavailable(
                f"Databento HTTP {resp.status_code} for {sym}"
            )
        data = resp.json()
        if not data:
            raise MarketDataUnavailable(f"No Databento quote results for {sym}")
        rec = data[0] if isinstance(data, list) else data
        ts_ns = int(rec["ts_event"])
        return InstitutionalTick(
            symbol=sym,
            ts_event_ns=ts_ns,
            ts_available_ns=int(rec.get("ts_recv", ts_ns)),
            bid_px=float(rec["bid_px_00"]),
            ask_px=float(rec["ask_px_00"]),
            bid_sz=float(rec["bid_sz_00"]),
            ask_sz=float(rec["ask_sz_00"]),
            venue="XNAS.ITCH",
            provider="databento",
        )


def apply_corporate_actions(
    raw_price: float,
    split_factor: float = 1.0,
    cash_dividend: float = 0.0,
) -> float:
    """Adjust historical quote/bar price for splits and cash dividends."""
    if split_factor <= 0.0:
        raise ValueError("split_factor must be positive")
    adjusted = (float(raw_price) - float(cash_dividend)) / float(split_factor)
    return max(adjusted, 0.0)


def require_institutional_feed(provider_name: str) -> None:
    """Capability gate: refuse retail daily-bar feeds for tick/L2 microstructure strategies."""
    normalized = provider_name.strip().lower()
    if normalized not in ("databento", "polygon"):
        raise MarketDataUnavailable(
            f"Provider {provider_name!r} lacks nanosecond PIT L2 depth; "
            "institutional tick strategies require 'databento' or 'polygon'."
        )


def sanitize_news_headline(text: str, max_len: int = 280) -> str:
    """Strip control chars and prompt-injection delimiters from untrusted news headlines."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(text))
    cleaned = re.sub(r"(###|<\|.*?\|>|System:|Instruction:|Assistant:)", " ", cleaned, flags=re.IGNORECASE)
    return " ".join(cleaned.split())[:max_len]
