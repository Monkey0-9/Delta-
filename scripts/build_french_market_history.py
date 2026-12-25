"""Import a retrospective US market research index from French daily factors.

The compounded index is derived from published Mkt-RF + RF returns. It is
not a traded instrument, an original quote, or a point-in-time vintage.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
from core.net import urlopen_checked
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/F-F_Research_Data_Factors_daily_CSV.zip"


def parse_market_returns(text: str) -> list[tuple[str, float]]:
    result = []
    header_seen = False
    for fields in csv.reader(io.StringIO(text)):
        if len(fields) >= 5 and fields[1].strip() == "Mkt-RF":
            if [v.strip() for v in fields[1:5]] != ["Mkt-RF", "SMB", "HML", "RF"]:
                raise ValueError("Unexpected factor schema")
            header_seen = True
            continue
        if not fields or not fields[0].strip().isdigit() or len(fields[0].strip()) != 8:
            continue
        if not header_seen or len(fields) != 5:
            raise ValueError("Daily factor rows require the documented header")
        date = datetime.strptime(fields[0].strip(), "%Y%m%d").date().isoformat()
        market, risk_free = float(fields[1]), float(fields[4])
        if market in (-99.99, -999.) or risk_free in (-99.99, -999.):
            raise ValueError("Missing market/risk-free observation")
        value = (market + risk_free) / 100.
        if not math.isfinite(value) or value <= -1:
            raise ValueError("Invalid market total return")
        if result and date <= result[-1][0]:
            raise ValueError("Duplicate or unordered observation")
        result.append((date, value))
    if not result:
        raise ValueError("No daily factor observations")
    return result


def build(output: Path) -> dict:
    with urlopen_checked(URL, timeout=60) as response:
        payload = response.read(10_000_001)
    if len(payload) > 10_000_000:
        raise ValueError("Archive exceeds resource limit")
    digest = hashlib.sha256(payload).hexdigest()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        files = [f for f in archive.infolist() if f.filename.lower().endswith(".csv")]
        if len(files) != 1 or files[0].file_size > 20_000_000:
            raise ValueError("Unexpected factor archive")
        observations = parse_market_returns(archive.read(files[0]).decode("utf-8-sig"))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.with_suffix(".source.zip").write_bytes(payload)
    wealth = 100.
    temporary = output.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        for date, value in observations:
            wealth *= 1. + value
            if not math.isfinite(wealth) or wealth <= 0:
                raise ValueError("Invalid compounded wealth")
            event = datetime.fromisoformat(date).replace(hour=23, tzinfo=timezone.utc)
            row = {"venue": "RESEARCH", "instrument_id": "FF_US_MARKET_RECONSTRUCTED",
                   "currency": "USD", "source_id": URL, "source_version": digest,
                   "source_hash": digest, "close": wealth, "market_total_return": value,
                   "series_kind": "RECONSTRUCTED_RESEARCH_WEALTH_INDEX",
                   "timestamp_quality": "MODELED_NOT_OBSERVED", "point_in_time_verified": False,
                   "execution_eligible": False}
            for minutes, field in enumerate(("event_time", "published_time", "available_time", "decision_time")):
                row[field] = (event + timedelta(minutes=minutes)).isoformat()
            stream.write(json.dumps(row) + "\n")
    temporary.replace(output)
    manifest = {"source": URL, "source_sha256": digest,
                "dataset_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                "rows": len(observations), "first_date": observations[0][0], "last_date": observations[-1][0],
                "retrieved_utc": datetime.now(timezone.utc).isoformat(),
                "transform": "100 * cumulative product(1 + (Mkt-RF + RF)/100)",
                "point_in_time_verified": False, "execution_eligible": False,
                "license_status": "Public research download; redistribution rights not established",
                "limitations": "Current revised vintage; modeled timestamps; constructed research portfolio, not executable quotes"}
    output.with_suffix(".manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("artifacts/datasets/french_market_history.jsonl"))
    print(json.dumps(build(parser.parse_args().output), indent=2))
