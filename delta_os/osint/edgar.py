"""DELTA OSINT — SEC EDGAR Corporate Filings & Regulatory Intelligence.

Provides PIT-compliant extraction and parsing for:
- Corporate Identity & SIC Industry Classification.
- Form 10-K (Annual Reports & Audited Financial Statements).
- Form 10-Q (Quarterly Financial Disclosures & MD&A).
- Form 8-K (Unscheduled Material Events & Corporate Announcements).
- Form 4 (Insider Transactions by C-Suite Executives and Directors).

Follows SEC fair-access policies with institutional headers and local cache fallback.
"""
from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

from defusedxml import ElementTree as ET

from delta_os.osint.models import (
    InsiderTransaction,
    OsintEntityInfo,
    OsintFiling,
    OsintProvenance,
)

# Reference canonical CIK mapping for institutional liquidity leaders
CANONICAL_CIKS: Dict[str, Tuple[str, str, str, str, str, str]] = {
    # Symbol: (CIK, Company Name, SIC, Industry, Sector, Exchange)
    "NVDA": ("0001045810", "NVIDIA CORP", "3674", "Semiconductors & Related Devices", "Technology", "NASDAQ"),
    "AAPL": ("0000320193", "Apple Inc.", "3571", "Electronic Computers", "Technology", "NASDAQ"),
    "MSFT": ("0000789019", "MICROSOFT CORP", "7372", "Services-Prepackaged Software", "Technology", "NASDAQ"),
    "AMZN": ("0001018724", "AMAZON COM INC", "5961", "Retail-Catalog & Mail-Order Houses", "Consumer Cyclical", "NASDAQ"),
    "GOOGL": ("0001652044", "Alphabet Inc.", "7370", "Services-Computer Programming, Data Processing", "Communication Services", "NASDAQ"),
    "META": ("0001326801", "Meta Platforms, Inc.", "7370", "Services-Computer Programming, Data Processing", "Communication Services", "NASDAQ"),
    "TSLA": ("0001318605", "Tesla, Inc.", "3711", "Motor Vehicles & Passenger Car Bodies", "Consumer Cyclical", "NASDAQ"),
    "JPM": ("0000019617", "JPMORGAN CHASE & CO", "6021", "National Commercial Banks", "Financials", "NYSE"),
    "SPY": ("0000884394", "SPDR S&P 500 ETF TRUST", "6722", "Management Investment Offices, Open-End", "ETF / Index", "NYSE Arca"),
    "QQQ": ("0001067839", "INVESCO QQQ TRUST", "6722", "Management Investment Offices, Open-End", "ETF / Index", "NASDAQ"),
}


_SEC_REQUEST_LOCK = Lock()
_SEC_LAST_REQUEST = 0.0


def _sec_get(url, **kwargs):
    """Keep this process below SEC request limits, including concurrent clients."""
    import httpx
    global _SEC_LAST_REQUEST
    with _SEC_REQUEST_LOCK:
        time.sleep(max(0.0, 0.12 - (time.monotonic() - _SEC_LAST_REQUEST)))
        _SEC_LAST_REQUEST = time.monotonic()
        return httpx.get(url, **kwargs)


class SecEdgarClient:
    """Institutional client for SEC EDGAR regulatory disclosure data."""

    def __init__(self, cache_dir: Optional[str | Path] = None) -> None:
        self.cache_dir = Path(cache_dir or "data/fundamentals_cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.user_agent = "DeltaOS/2.12 (compliance-quant@delta.io; research use)"

    def resolve_entity(self, symbol: str, demo: bool = False) -> OsintEntityInfo:
        """Resolve corporate registration, CIK, and master data."""
        sym = symbol.strip().upper()
        record = None if demo else self._lookup_ticker(sym)
        if record:
            cik, name = str(record["cik_str"]).zfill(10), record["title"]
            sic = ind = sec = ex = "UNAVAILABLE"
            prov = OsintProvenance.SEC_EDGAR
        elif sym in CANONICAL_CIKS:
            cik, name, sic, ind, sec, ex = CANONICAL_CIKS[sym]
            prov = OsintProvenance.SYNTHETIC_DEMO if demo else OsintProvenance.CACHED_FALLBACK
        elif demo:
            pseudo_cik = f"{abs(hash(sym)) % 9000000 + 1000000:010d}"
            cik, name, sic, ind, sec, ex = (
                pseudo_cik,
                f"{sym} INC. (DEMO)",
                "7370",
                "General Commercial & Technology",
                "Equities",
                "NYSE / NASDAQ",
            )
            prov = OsintProvenance.SYNTHETIC_DEMO
        else:
            # Truthful fail-closed: uncataloged ticker returns UNRESOLVED, never fake pseudo-CIK
            return OsintEntityInfo(
                symbol=sym,
                company_name="UNRESOLVED",
                cik="UNRESOLVED",
                sic_code="UNRESOLVED",
                industry="UNRESOLVED",
                sector="UNRESOLVED",
                exchange="UNRESOLVED",
                fiscal_year_end="",
                state_location="",
                website="",
                market_cap_tier="UNRESOLVED",
                key_executives=[],
                auditor="UNRESOLVED",
                provenance=OsintProvenance.UNAVAILABLE,
            )

        return OsintEntityInfo(
            symbol=sym,
            company_name=name,
            cik=cik,
            sic_code=sic,
            industry=ind,
            sector=sec,
            exchange=ex,
            fiscal_year_end="UNAVAILABLE",
            state_location="UNAVAILABLE",
            website="",
            market_cap_tier="UNAVAILABLE",
            key_executives=[],
            auditor="UNAVAILABLE",
            provenance=prov,
        )

    def _lookup_ticker(self, symbol: str):
        """Resolve tickers outside the bundled reference table using SEC's registry."""
        if symbol in CANONICAL_CIKS:
            return None
        try:
            response = _sec_get("https://www.sec.gov/files/company_tickers.json",
                                 headers={"User-Agent": self.user_agent}, timeout=8.0)
            response.raise_for_status()
            for row in response.json().values():
                if str(row.get("ticker", "")).upper().replace(".", "-") == symbol.replace(".", "-"):
                    cik = str(row.get("cik_str", ""))
                    if cik.isdigit() and len(cik) <= 10 and row.get("title"):
                        return row
        except Exception:
            pass
        return None

    @staticmethod
    def _parse_form4(xml: str, filing_date: str, accession: str, url: str):
        """One row per reported transaction, without duplicating joint ownership."""
        if "<!DOCTYPE" in xml.upper() or "<!ENTITY" in xml.upper():
            return []
        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            return []
        for node in root.iter():
            node.tag = node.tag.rsplit("}", 1)[-1]
        if root.tag != "ownershipDocument":
            return []
        names, titles = [], []
        for owner in root.findall("reportingOwner"):
            names.append(owner.findtext("reportingOwnerId/rptOwnerName") or "UNAVAILABLE")
            relation = owner.find("reportingOwnerRelationship")
            if relation is not None:
                title = relation.findtext("officerTitle")
                if title:
                    titles.append(title)
                for flag, label in [("isDirector", "Director"), ("isTenPercentOwner", "10% Owner"), ("isOfficer", "Officer")]:
                    if relation.findtext(flag) in ("1", "true"):
                        titles.append(label)
        rows = []
        codes = {"P": "BUY", "S": "SELL", "A": "GRANT", "M": "OPTION_EXERCISE", "G": "GIFT"}
        for node in root.iter():
            if node.tag not in ("nonDerivativeTransaction", "derivativeTransaction"):
                continue
            try:
                shares = float(node.findtext("transactionAmounts/transactionShares/value", ""))
                raw_price = node.findtext("transactionAmounts/transactionPricePerShare/value")
                price = float(raw_price) if raw_price and raw_price.strip() else None
                date = node.findtext("transactionDate/value", "")
                datetime.strptime(date, "%Y-%m-%d")
                datetime.strptime(filing_date, "%Y-%m-%d")
                if date > filing_date or not math.isfinite(shares) or shares < 0:
                    continue
                if price is not None and (not math.isfinite(price) or price < 0):
                    continue
            except (ValueError, TypeError):
                continue
            code = node.findtext("transactionCoding/transactionCode", "")
            rows.append(InsiderTransaction(
                filer_name="; ".join(names) or "UNAVAILABLE", title="; ".join(dict.fromkeys(titles)) or "UNAVAILABLE",
                transaction_type=codes.get(code, "OTHER:" + code if code else "UNAVAILABLE"),
                shares=shares, price=price, total_value=shares * price if price is not None else None,
                filing_date=filing_date, transaction_date=date,
                accession_number=accession, document_url=url,
                security_type="DERIVATIVE" if node.tag == "derivativeTransaction" else "NON_DERIVATIVE",
                transaction_code=code,
            ))
        return rows

    def _fetch_submissions(self, cik: str) -> Optional[Dict[str, Any]]:
        """Fetch live SEC EDGAR submissions JSON for a 10-digit CIK (with local cache)."""
        cache_file = self.cache_dir / f"CIK{cik}.json"
        try:

            r = _sec_get(
                f"https://data.sec.gov/submissions/CIK{cik}.json",
                headers={"User-Agent": self.user_agent, "Accept": "application/json"},
                timeout=8.0,
            )
            if r.status_code == 200:
                data = r.json()
                cache_file.write_text(json.dumps(data), encoding="utf-8")
                return data
        except Exception:
            pass
        if cache_file.exists():
            try:
                return json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    def get_filings(self, symbol: str, limit: int = 5, demo: bool = False) -> List[OsintFiling]:
        """Retrieve recent periodic disclosures (10-K, 10-Q, 8-K) from live SEC EDGAR."""
        if limit <= 0:
            return []
        sym = symbol.strip().upper()
        entity = self.resolve_entity(sym, demo=demo)
        if entity.cik == "UNRESOLVED":
            return []

        cik = entity.cik
        if demo:
            prov = OsintProvenance.SYNTHETIC_DEMO
            as_of_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            return [
                OsintFiling(
                    accession_number=f"{cik}-demo-0001",
                    form="10-Q",
                    filing_date=as_of_date,
                    acceptance_time=f"{as_of_date}T20:00:00Z",
                    period_end=as_of_date,
                    description=f"{sym} Demo Quarterly Report",
                    items=["Part I Financial Information"],
                    sentiment_polarity=0.1,
                    material_insights=["Demo filing record"],
                    document_url=f"https://www.sec.gov/edgar/browse/?CIK={cik}",
                    provenance=prov,
                )
            ][:limit]

        sub = self._fetch_submissions(cik)
        if not sub:
            return []
        recent = sub.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        filing_dates = recent.get("filingDate", [])
        report_dates = recent.get("reportDate", [])
        acc_nums = recent.get("accessionNumber", [])
        accept_times = recent.get("acceptanceDateTime", [])
        descs = recent.get("primaryDocDescription", [])
        items_list = recent.get("items", [])

        filings: List[OsintFiling] = []
        for i, form in enumerate(forms):
            if form not in ("10-K", "10-Q", "8-K"):
                continue
            f_date = str(filing_dates[i]) if i < len(filing_dates) else ""
            r_date = str(report_dates[i]) if i < len(report_dates) and report_dates[i] else f_date
            if r_date > f_date and f_date:
                r_date = f_date
            acc = str(acc_nums[i]) if i < len(acc_nums) else ""
            raw_acc_time = accept_times[i] if i < len(accept_times) else ""
            # Date-only fallback must be conservative end-of-day UTC to avoid pre-market lookahead.
            acc_time = str(raw_acc_time) if raw_acc_time else (f"{f_date}T23:59:59Z" if f_date else "")
            desc = str(descs[i]) if i < len(descs) and descs[i] else f"{sym} Form {form} filing"
            raw_items = items_list[i] if i < len(items_list) else []
            item_strs = [str(raw_items)] if isinstance(raw_items, str) and raw_items else (list(raw_items) if isinstance(raw_items, list) else [])
            filings.append(
                OsintFiling(
                    accession_number=acc,
                    form=str(form),
                    filing_date=f_date,
                    acceptance_time=acc_time,
                    period_end=r_date,
                    description=desc,
                    items=item_strs,
                    sentiment_polarity=0.0,
                    material_insights=[f"SEC EDGAR verified {form} filed on {f_date}"],
                    document_url=f"https://www.sec.gov/edgar/browse/?CIK={cik}",
                    provenance=OsintProvenance.SEC_EDGAR,
                )
            )
            if len(filings) >= limit:
                break
        return filings

    def get_insider_transactions(self, symbol: str, limit: int = 5, demo: bool = False) -> List[InsiderTransaction]:
        """Retrieve recent Form 4 insider filing records from live SEC EDGAR."""
        if limit <= 0:
            return []
        sym = symbol.strip().upper()
        entity = self.resolve_entity(sym, demo=demo)
        if entity.cik == "UNRESOLVED":
            return []

        if demo:
            as_of_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            return [
                InsiderTransaction(
                    filer_name="Demo Officer",
                    title="Officer",
                    transaction_type="SELL",
                    shares=1000,
                    price=100.0,
                    total_value=100000.0,
                    filing_date=as_of_date,
                    transaction_date=as_of_date,
                    provenance=OsintProvenance.SYNTHETIC_DEMO,
                )
            ][:limit]

        sub = self._fetch_submissions(entity.cik)
        if not sub:
            return []
        recent = sub.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        filing_dates = recent.get("filingDate", [])
        acc_nums = recent.get("accessionNumber", [])
        documents = recent.get("primaryDocument", [])
        txs: List[InsiderTransaction] = []
        if limit <= 0:
            return []
        # Bound archive requests when documents are missing or SEC denies access.
        attempts = 0
        for i, form in enumerate(forms):
            if str(form) not in ("4", "4/A"):
                continue
            if i >= min(len(acc_nums), len(documents), len(filing_dates)):
                continue
            acc, doc = str(acc_nums[i]), str(documents[i]).split("/")[-1]
            if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", acc) or not re.fullmatch(r"[\w.-]+\.xml", doc):
                continue
            url = f"https://www.sec.gov/Archives/edgar/data/{int(entity.cik)}/{acc.replace('-', '')}/{doc}"
            attempts += 1
            try:
                response = _sec_get(url, headers={"User-Agent": self.user_agent}, timeout=8.0)
                response.raise_for_status()
                txs.extend(self._parse_form4(response.text, str(filing_dates[i]), acc, url))
            except Exception:
                pass
            if len(txs) >= limit or attempts >= min(limit * 2, 20):
                break
        return txs[:limit]


__all__ = ["CANONICAL_CIKS", "SecEdgarClient"]
