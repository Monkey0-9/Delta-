"""Latest available macro observations; not a historical point-in-time feed."""
from __future__ import annotations

import math
import os
from datetime import datetime, timezone

from delta_os.osint.models import OsintMacroData, OsintProvenance


class MacroIntelligenceEngine:
    """Fetch reported observations, preserving source dates and missing values."""

    def _fred(self, series: str, key: str, units: str = "lin"):
        try:
            import httpx
            response = httpx.get(
                "https://api.stlouisfed.org/fred/series/observations",
                params={"series_id": series, "api_key": key, "file_type": "json",
                        "sort_order": "desc", "limit": 30, "units": units}, timeout=8.0,
            )
            response.raise_for_status()
            for row in response.json().get("observations", []):
                try:
                    value = float(row["value"])
                    date = row["date"]
                    datetime.fromisoformat(date)
                    if math.isfinite(value) and date <= datetime.now(timezone.utc).date().isoformat():
                        return value, date, "FRED:" + series
                except (ValueError, KeyError, TypeError):
                    continue
        except Exception:
            pass
        return None

    def _yahoo(self, symbol: str):
        try:
            import yfinance as yf
            history = yf.Ticker(symbol).history(period="5d", auto_adjust=False, timeout=8)
            closes = history["Close"].dropna()
            if not closes.empty:
                value = float(closes.iloc[-1])
                date = closes.index[-1].isoformat()
                if math.isfinite(value):
                    return value, date, "YAHOO:" + symbol
        except Exception:
            pass
        return None

    def get_macro_backdrop(self, vix=None, us10y=None, us2y=None,
                           fed_funds=None, cpi_yoy=None, demo=False) -> OsintMacroData:
        values = dict(vix=vix, us10y_yield=us10y, us2y_yield=us2y,
                      fed_funds_rate=fed_funds, cpi_yoy=cpi_yoy, dxy_index=None)
        custom = any(v is not None for v in values.values())
        for value in values.values():
            if value is not None and not math.isfinite(value):
                raise ValueError("Macro overrides must be finite")
        metadata = {}
        for name, value in values.items():
            if value is not None:
                metadata[name] = {"source": "USER_OVERRIDE", "observation_date": "UNAVAILABLE"}
        if demo:
            defaults = dict(vix=15.8, us10y_yield=4.22, us2y_yield=3.98,
                            fed_funds_rate=4.85, cpi_yoy=2.5, dxy_index=103.4)
            for name, value in defaults.items():
                if values[name] is None:
                    values[name] = value
                    metadata[name] = {"source": "SYNTHETIC_DEMO", "observation_date": "UNAVAILABLE"}
        elif not custom:
            key = os.environ.get("FRED_API_KEY")
            series = dict(vix="VIXCLS", us10y_yield="DGS10", us2y_yield="DGS2",
                          fed_funds_rate="DFF", cpi_yoy="CPIAUCSL")
            for name, sid in series.items():
                result = self._fred(sid, key, "pc1" if name == "cpi_yoy" else "lin") if key else None
                if result:
                    values[name], date, source = result
                    metadata[name] = {"source": source, "observation_date": date}
            for name, ticker in dict(vix="^VIX", us10y_yield="^TNX", dxy_index="DX-Y.NYB").items():
                if values[name] is None:
                    result = self._yahoo(ticker)
                    if result:
                        values[name], date, source = result
                        metadata[name] = {"source": source, "observation_date": date}
        for name in values:
            metadata.setdefault(name, {"source": "UNAVAILABLE", "observation_date": "UNAVAILABLE"})
        spread = None
        if values["us10y_yield"] is not None and values["us2y_yield"] is not None:
            spread = round(values["us10y_yield"] - values["us2y_yield"], 3)
        volatility = values["vix"]
        regime = "UNAVAILABLE" if volatility is None else (
            "LOW_VOL_EXPANSION" if volatility < 15 else "NORMAL_BALANCED" if volatility < 20
            else "ELEVATED_VOLATILITY" if volatility < 30 else "HIGH_STRESS_CRISIS")
        if demo or custom:
            provenance = OsintProvenance.SYNTHETIC_DEMO
        elif not any(v is not None for v in values.values()):
            provenance = OsintProvenance.UNAVAILABLE
        else:
            provenance = "MIXED_MACRO_SOURCES" if any(
                m["source"].startswith("YAHOO") for m in metadata.values()
            ) else OsintProvenance.FRED_MACRO
        commentary = "Yield curve UNAVAILABLE." if spread is None else (
            f"Inverted yield curve ({spread:+.2f}%)." if spread < 0 else f"Non-inverted yield curve ({spread:+.2f}%).")
        commentary += " [" + provenance + "] " + "; ".join(
            f"{name}: {m['source']} ({m['observation_date']})" for name, m in metadata.items())
        return OsintMacroData(
            as_of=datetime.now(timezone.utc).isoformat(), **values,
            yield_spread_10y_2y=spread, is_curve_inverted=None if spread is None else spread < 0,
            volatility_regime=regime, macro_commentary=commentary,
            provenance=provenance, observations=metadata,
        )
