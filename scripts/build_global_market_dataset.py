"""Build a PIT-metadata-checked multi-exchange market dataset using yfinance.

Fetches multi-year daily OHLCV histories across NYSE, NASDAQ, HKEX, CME, LSE,
TSE, SSE, and SZSE, aligns each observation to its exchange's local close
timestamp via GlobalExchangeCalendar, and records source provenance hashes.

Note: Yahoo Finance daily bars reflect provider-reported close values and
corporate-action adjustments; survivorship and exchange-feed licensing require
institutional data subscriptions for production deployment.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import yfinance as yf

from data.market.global_calendars import GlobalExchangeCalendar

GLOBAL_UNIVERSE: tuple[tuple[str, str, str, str], ...] = (
    ("NYSE", "SPY", "SPY", "USD"),
    ("NYSE", "JPM", "JPM", "USD"),
    ("NASDAQ", "QQQ", "QQQ", "USD"),
    ("NASDAQ", "NVDA", "NVDA", "USD"),
    ("HKEX", "0700.HK", "0700.HK", "HKD"),
    ("HKEX", "9988.HK", "9988.HK", "HKD"),
    ("CME", "ES=F", "ES=F", "USD"),
    ("CME", "GC=F", "GC=F", "USD"),
    ("LSE", "HSBA.L", "HSBA.L", "GBP"),
    ("LSE", "SHEL.L", "SHEL.L", "GBP"),
    ("TSE", "7203.T", "7203.T", "JPY"),
    ("TSE", "6758.T", "6758.T", "JPY"),
    ("SSE", "600519.SS", "600519.SS", "CNY"),
    ("SSE", "601318.SS", "601318.SS", "CNY"),
    ("SZSE", "000858.SZ", "000858.SZ", "CNY"),
    ("SZSE", "300750.SZ", "300750.SZ", "CNY"),
)

EXPANDED_GLOBAL_UNIVERSE: tuple[tuple[str, str, str, str], ...] = GLOBAL_UNIVERSE + (
    ("EURONEXT", "MC.PA", "MC.PA", "EUR"),
    ("XETRA", "SAP.DE", "SAP.DE", "EUR"),
    ("SIX", "NESN.SW", "NESN.SW", "CHF"),
    ("SGX", "D05.SI", "D05.SI", "SGD"),
    ("NSE", "RELIANCE.NS", "RELIANCE.NS", "INR"),
    ("TSX", "RY.TO", "RY.TO", "CAD"),
    ("ASX", "CBA.AX", "CBA.AX", "AUD"),
    ("KRX", "005930.KS", "005930.KS", "KRW"),
    ("B3", "VALE3.SA", "VALE3.SA", "BRL"),
    ("CME", "CL=F", "CL=F", "USD"),
    ("CME", "ZN=F", "ZN=F", "USD"),
    ("CRYPTO_247", "BTC-USD", "BTC-USD", "USD"),
)


# Fixed research universe, not a historical constituent series. Explicitly
# survivorship-biased and subject to provider availability/entitlements.
US_PANEL_UNIVERSE = tuple((venue, ticker, ticker, "USD") for venue, tickers in (
    ("NYSE", ("SPY","DIA","IWM","JPM","BAC","WFC","GS","MS","XOM","CVX","KO","PG",
              "JNJ","UNH","WMT","HD","CAT","GE","IBM","DIS")),
    ("NASDAQ", ("QQQ","AAPL","MSFT","NVDA","AMZN","GOOGL","META","AVGO","AMD","INTC",
                "CSCO","ADBE","COST","PEP","NFLX","QCOM")),
) for ticker in tickers)


def build_global_dataset(
    output_path: Path,
    period: str = "3y",
    expanded: bool = False,
    start: str | None = None,
    end: str | None = None,
    us_panel: bool = False,
) -> dict:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    summary: dict[str, dict] = {}
    rows: list[dict] = []
    source_version = getattr(yf, "__version__", "unknown")
    if expanded and us_panel:
        raise ValueError("Choose expanded global or US research panel, not both")
    universe = US_PANEL_UNIVERSE if us_panel else (EXPANDED_GLOBAL_UNIVERSE if expanded else GLOBAL_UNIVERSE)

    for venue, instrument_id, ticker, currency in universe:
        cal = GlobalExchangeCalendar(venue)
        tz = ZoneInfo(cal.timezone_name)
        close_t = cal.close_time_local()

        request = {"start": start, "end": end} if start else {"period": period}
        # Q-002: auto_adjust=False preserves raw unadjusted historical prices so
        # future splits/dividends never retroactively alter past decision-time bars.
        hist = yf.Ticker(ticker).history(**request, interval="1d", auto_adjust=False)
        if hist is None or hist.empty:
            summary[f"{venue}:{instrument_id}"] = {"status": "UNAVAILABLE", "rows": 0}
            continue

        close_values = hist["Close"].to_numpy(dtype=float)
        invalid_close = ~np.isfinite(close_values) | (close_values <= 0)
        if invalid_close.any():
            summary[f"{venue}:{instrument_id}"] = {
                "status": "QUARANTINED", "rows": 0,
                "provider_rows": len(hist), "unsupported_close_rows": int(invalid_close.sum()),
                "reason": "Current log-return/price trainer cannot represent nonpositive or missing closes; entire series withheld",
            }
            print(f"Quarantined {venue}:{instrument_id}: unsupported close observations", flush=True)
            continue
        raw_payload = hist[["Open", "High", "Low", "Close", "Volume"]].to_json(date_format="iso")
        source_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()

        prev_decision: datetime | None = None
        kept = 0
        nan_ohlcv = 0
        zero_vol_bars = 0
        outlier_returns = 0
        prev_close: float | None = None
        for idx, bar in hist.iterrows():
            c = float(bar["Close"])
            if not np.isfinite(c) or c <= 0:
                continue
            o = float(bar.get("Open", c))
            h = float(bar.get("High", c))
            l = float(bar.get("Low", c))
            v = float(bar.get("Volume", 0.0))
            if not (np.isfinite(o) and o > 0):
                o = c
                nan_ohlcv += 1
            if not (np.isfinite(h) and h > 0):
                h = max(o, c)
                nan_ohlcv += 1
            if not (np.isfinite(l) and l > 0):
                l = min(o, c)
                nan_ohlcv += 1
            if not np.isfinite(v) or v < 0:
                v = 0.0
                nan_ohlcv += 1
            if v == 0.0:
                zero_vol_bars += 1
            if prev_close is not None and prev_close > 0:
                if abs(c / prev_close - 1.0) > 0.25:
                    outlier_returns += 1
            prev_close = c

            bar_date = idx.date() if hasattr(idx, "date") else datetime.fromisoformat(str(idx)).date()
            event_dt = datetime.combine(bar_date, close_t, tzinfo=tz)
            if prev_decision is not None and event_dt <= prev_decision:
                continue
            published_dt = event_dt + timedelta(seconds=60)
            available_dt = event_dt + timedelta(seconds=120)
            decision_dt = event_dt + timedelta(seconds=180)
            prev_decision = decision_dt
            rows.append({
                "venue": venue,
                "instrument_id": instrument_id,
                "currency": currency,
                "source_id": f"yfinance:{ticker}",
                "source_version": str(source_version),
                "source_hash": source_hash,
                "timestamp_quality": "MODELED_NOT_OBSERVED",
                "point_in_time_verified": False,
                "execution_eligible": False,
                "event_time": event_dt.isoformat(),
                "published_time": published_dt.isoformat(),
                "available_time": available_dt.isoformat(),
                "decision_time": decision_dt.isoformat(),
                "open": o,
                "high": max(h, o, c),
                "low": min(l, o, c),
                "close": c,
                "adj_close": float(bar["Adj Close"]) if "Adj Close" in bar and np.isfinite(bar["Adj Close"]) else c,
                "dividends": float(bar.get("Dividends", 0.0) or 0.0),
                "stock_splits": float(bar.get("Stock Splits", 0.0) or 0.0),
                "auto_adjust": False,
                "volume": v,
            })
            kept += 1
        summary[f"{venue}:{instrument_id}"] = {
            "status": "FETCHED" if kept > 0 else "UNAVAILABLE",
            "rows": kept,
            "currency": currency,
            "source_hash": source_hash,
            "zero_volume_bars": zero_vol_bars,
            "nan_repaired_fields": nan_ohlcv,
            "outlier_gt25pct_returns": outlier_returns,
            "first_date": str(hist.index.min().date()),
            "last_date": str(hist.index.max().date()),
        }
        print(f"Fetched {venue}:{instrument_id}: {kept} rows", flush=True)

    temporary = output_path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")

    temporary.replace(output_path)
    dataset_sha256 = hashlib.sha256(output_path.read_bytes()).hexdigest()
    manifest = {
        "output": str(output_path),
        "dataset_sha256": dataset_sha256,
        "total_rows": len(rows),
        "universe_size": len(universe),
        "requested_start": start,
        "requested_end_exclusive": end,
        "timestamp_quality": "MODELED_NOT_OBSERVED",
        "point_in_time_verified": False,
        "execution_eligible": False,
        "license_status": "Provider terms require review; no redistribution authorization established",
        "provenance": "yfinance daily auto_adjust=False (raw close + adj_close/dividends/splits; non-commercial research only)",
        "pit_invariant": "event_time <= published_time <= available_time <= decision_time enforced per venue TZ",
        "instruments": summary,
    }
    manifest_path = output_path.with_suffix(".manifest.json")
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("artifacts/datasets/global_exchanges_pit.jsonl"))
    parser.add_argument("--period", default="3y")
    parser.add_argument("--expanded", action="store_true")
    parser.add_argument("--us-panel", action="store_true", help="36 fixed US research instruments (survivorship-biased)")
    parser.add_argument("--start", help="Requested first date, YYYY-MM-DD; overrides period")
    parser.add_argument("--end", help="Exclusive end date, YYYY-MM-DD")
    args = parser.parse_args()
    if args.start:
        datetime.fromisoformat(args.start)
    if args.end:
        datetime.fromisoformat(args.end)
        if not args.start or args.end <= args.start:
            parser.error("--end requires --start and must follow it")
    summary = build_global_dataset(args.output, period=args.period, expanded=args.expanded, start=args.start, end=args.end)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
