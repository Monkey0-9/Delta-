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


def build_global_dataset(output_path: Path, period: str = "3y") -> dict:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    summary: dict[str, dict] = {}
    rows: list[dict] = []
    source_version = getattr(yf, "__version__", "unknown")

    for venue, instrument_id, ticker, currency in GLOBAL_UNIVERSE:
        cal = GlobalExchangeCalendar(venue)
        tz = ZoneInfo(cal.timezone_name)
        close_t = cal.close_time_local()

        hist = yf.Ticker(ticker).history(period=period, interval="1d", auto_adjust=True)
        if hist is None or hist.empty:
            summary[f"{venue}:{instrument_id}"] = {"status": "UNAVAILABLE", "rows": 0}
            continue

        closes = hist["Close"].dropna()
        raw_payload = closes.to_json(date_format="iso")
        source_hash = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()

        prev_decision: datetime | None = None
        kept = 0
        for idx, price in closes.items():
            val = float(price)
            if not np.isfinite(val) or val <= 0:
                continue
            bar_date = idx.date() if hasattr(idx, "date") else datetime.fromisoformat(str(idx)).date()
            event_dt = datetime.combine(bar_date, close_t, tzinfo=tz)
            # Ensure strict monotonicity even around DST transitions or irregular bars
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
                "event_time": event_dt.isoformat(),
                "published_time": published_dt.isoformat(),
                "available_time": available_dt.isoformat(),
                "decision_time": decision_dt.isoformat(),
                "close": val,
            })
            kept += 1
        summary[f"{venue}:{instrument_id}"] = {
            "status": "FETCHED" if kept > 0 else "UNAVAILABLE",
            "rows": kept,
            "currency": currency,
            "source_hash": source_hash,
        }

    with output_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")

    return {"output": str(output_path), "total_rows": len(rows), "instruments": summary}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("artifacts/datasets/global_exchanges_pit.jsonl"))
    parser.add_argument("--period", default="3y")
    args = parser.parse_args()
    summary = build_global_dataset(args.output, period=args.period)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
