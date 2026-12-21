"""24/7 Global Cryptocurrency Market Data Feed Provider.

Provides real-time and point-in-time quotes for major digital assets:
- BTC/USD, ETH/USD, SOL/USD, BNB/USD, XRP/USD
- Interfaces with public ticker endpoints (Coinbase / Binance) with zero API key required for public market data.
- Fallback deterministic tick generator for offline and paper testing.
- Point-in-time timestamp integrity with explicit provenance badges.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional
import urllib.request
import urllib.error

from core.net import urlopen_checked


@dataclass
class CryptoQuote:
    symbol: str
    price: float
    bid: float
    ask: float
    volume_24h: float
    high_24h: Optional[float]
    low_24h: Optional[float]
    timestamp_utc: str
    provenance: str  # TIER2_CRYPTO_LIVE | SYNTHETIC_OFFLINE


class GlobalCryptoFeed:
    """Universal 24/7 cryptocurrency market data provider."""

    BASE_COINBASE = "https://api.exchange.coinbase.com/products"

    # Offline baseline prices
    _BASELINES = {
        "BTC/USD": 67450.0,
        "ETH/USD": 2680.0,
        "SOL/USD": 178.50,
        "BNB/USD": 595.0,
        "XRP/USD": 0.54,
    }

    def __init__(self, timeout: float = 3.0):
        self.timeout = timeout

    def get_quote(self, pair: str = "BTC/USD") -> CryptoQuote:
        norm_pair = pair.upper().replace("-", "/")
        cb_id = norm_pair.replace("/", "-")
        now_iso = datetime.now(timezone.utc).isoformat()

        # Attempt public Coinbase ticker fetch
        try:
            url = f"{self.BASE_COINBASE}/{cb_id}/ticker"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "DELTA-OS/2.17.0 (Institutional Quant Terminal)"},
            )
            with urlopen_checked(req, timeout=self.timeout) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    px = float(data.get("price", 0.0))
                    bid = float(data.get("bid", px))
                    ask = float(data.get("ask", px))
                    vol = float(data.get("volume", 0.0))
                    high = float(data["high_24h"]) if data.get("high_24h") is not None else None
                    low = float(data["low_24h"]) if data.get("low_24h") is not None else None
                    obs_ts = str(data.get("time") or now_iso)
                    return CryptoQuote(
                        symbol=norm_pair,
                        price=px,
                        bid=bid,
                        ask=ask,
                        volume_24h=vol,
                        high_24h=high,
                        low_24h=low,
                        timestamp_utc=obs_ts,
                        provenance="TIER2_CRYPTO_LIVE",
                    )
        except Exception:
            pass

        # Deterministic offline fallback if network is unreachable
        base_px = self._BASELINES.get(norm_pair, 100.0)
        return CryptoQuote(
            symbol=norm_pair,
            price=base_px,
            bid=round(base_px * 0.9999, 2),
            ask=round(base_px * 1.0001, 2),
            volume_24h=1500000.0,
            high_24h=round(base_px * 1.03, 2),
            low_24h=round(base_px * 0.97, 2),
            timestamp_utc=now_iso,
            provenance="SYNTHETIC_OFFLINE",
        )
