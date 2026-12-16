"""Deterministic provider contracts: no credentials or network required."""
import json
from unittest.mock import Mock

import httpx
import pytest

from delta_os.osint.edgar import SecEdgarClient
from delta_os.osint.macro import MacroIntelligenceEngine
from delta_os.osint.models import OsintDossier


def test_missing_macro_stays_unavailable(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.setattr(MacroIntelligenceEngine, "_yahoo", lambda *a: None)
    macro = MacroIntelligenceEngine().get_macro_backdrop()
    assert macro.vix is None and macro.is_curve_inverted is None
    assert macro.provenance == "UNAVAILABLE"
    dossier = OsintDossier("X", "now", "NEUTRAL", 0, macro=macro)
    assert "UNAVAILABLE" in dossier.render_cli()
    assert "UNAVAILABLE" in dossier.render_markdown()
    json.dumps(dossier.to_dict(), allow_nan=False)


def test_partial_override_does_not_invent_missing_inputs():
    macro = MacroIntelligenceEngine().get_macro_backdrop(vix=32)
    assert macro.volatility_regime == "HIGH_STRESS_CRISIS"
    assert macro.us2y_yield is None and macro.cpi_yoy is None
    with pytest.raises(ValueError):
        MacroIntelligenceEngine().get_macro_backdrop(vix=float("nan"))


def test_fred_missing_observations_and_cpi_units(monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", "fixture-key")
    calls = []
    def get(url, **kwargs):
        calls.append(kwargs["params"])
        return httpx.Response(200, request=httpx.Request("GET", url), json={"observations": [
            {"date": "2025-01-03", "value": "."},
            {"date": "2025-01-02", "value": "NaN"},
            {"date": "2025-01-01", "value": "4.25"}]})
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(MacroIntelligenceEngine, "_yahoo", lambda *a: None)
    macro = MacroIntelligenceEngine().get_macro_backdrop()
    assert macro.us10y_yield == 4.25
    assert macro.observations["vix"]["observation_date"] == "2025-01-01"
    assert next(c for c in calls if c["series_id"] == "CPIAUCSL")["units"] == "pc1"


def test_yahoo_fallback_preserves_units(monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.setattr(MacroIntelligenceEngine, "_yahoo", lambda self, ticker: (4.2, "2025-01-01", "YAHOO:" + ticker))
    macro = MacroIntelligenceEngine().get_macro_backdrop()
    assert macro.us10y_yield == 4.2 and macro.us2y_yield is None
    assert macro.yield_spread_10y_2y is None


def form4(price="", code="S"):
    return f"""<ownershipDocument xmlns="urn:sec">
      <reportingOwner><reportingOwnerId><rptOwnerName>Jane Doe</rptOwnerName></reportingOwnerId>
      <reportingOwnerRelationship><isDirector>1</isDirector></reportingOwnerRelationship></reportingOwner>
      <nonDerivativeTable><nonDerivativeTransaction>
      <transactionDate><value>2025-01-01</value></transactionDate>
      <transactionCoding><transactionCode>{code}</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>12.5</value></transactionShares>
      <transactionPricePerShare>{price}</transactionPricePerShare></transactionAmounts>
      </nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>"""


def test_form4_actual_values_and_missing_price():
    rows = SecEdgarClient._parse_form4(form4("<value>2</value>"), "2025-01-02", "acc", "url")
    assert len(rows) == 1
    row = rows[0]
    assert row.shares == 12.5 and row.price == 2 and row.total_value == 25
    assert row.transaction_type == "SELL" and row.filer_name == "Jane Doe"
    missing = SecEdgarClient._parse_form4(form4(), "2025-01-02", "acc", "url")[0]
    assert missing.price is None and missing.total_value is None
    dossier = OsintDossier("X", "now", "NEUTRAL", 0, insider_trades=[missing])
    assert "UNAVAILABLE" in dossier.render_cli()
    assert "UNAVAILABLE" in dossier.render_markdown()
    assert not SecEdgarClient._parse_form4(form4(), "2024-01-01", "acc", "url")
    assert not SecEdgarClient._parse_form4("<broken>", "2025-01-02", "acc", "url")


def test_live_registry_and_archive_url(monkeypatch, tmp_path):
    client = SecEdgarClient(tmp_path)
    seen = []
    def get(url, **kwargs):
        seen.append(url)
        if "company_tickers" in url:
            return httpx.Response(200, request=httpx.Request("GET", url), json={"0": {
                "cik_str": 12345, "ticker": "TEST", "title": "Test Corp"}})
        return httpx.Response(200, request=httpx.Request("GET", url), text=form4("<value>2</value>"))
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(client, "_fetch_submissions", Mock(return_value={"filings": {"recent": {
        "form": ["4"], "filingDate": ["2025-01-02"], "accessionNumber": ["0000012345-25-000001"],
        "primaryDocument": ["xslF345X05/ownership.xml"]}}}))
    entity = client.resolve_entity("test")
    assert entity.cik == "0000012345" and entity.auditor == "UNAVAILABLE"
    assert not entity.key_executives
    rows = client.get_insider_transactions("TEST")
    assert len(rows) == 1 and rows[0].total_value == 25
    assert seen[-1].endswith("/12345/000001234525000001/ownership.xml")


def test_macro_cli_and_repl_offline(monkeypatch):
    from typer.testing import CliRunner

    from apps.cli.main import app
    from delta_os.repl import Terminal
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    monkeypatch.setattr(MacroIntelligenceEngine, "_yahoo", lambda *args: None)
    result = CliRunner().invoke(app, ["osint", "--section", "macro"])
    assert result.exit_code == 0, result.output
    assert "UNAVAILABLE" in result.output
    result = CliRunner().invoke(app, ["osint", "--section", "macro", "--format", "json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["vix"] is None
    assert json.loads(result.output)["provenance"] == "UNAVAILABLE"
    assert json.loads(result.output)["observations"]["vix"]["source"] == "UNAVAILABLE"
    assert "UNAVAILABLE" in Terminal()._c_osint(["NVDA", "macro"])


def test_provider_failure_no_fake_rows(monkeypatch, tmp_path):
    def fail(*args, **kwargs):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(httpx, "get", fail)
    assert MacroIntelligenceEngine()._fred("DGS2", "key") is None
    client = SecEdgarClient(tmp_path)
    assert client.resolve_entity("MISSING").provenance == "UNAVAILABLE"
    assert client.get_insider_transactions("NVDA") == []


def test_derivative_and_unknown_code():
    xml = form4("<value>0</value>", "F").replace("nonDerivative", "derivative")
    row = SecEdgarClient._parse_form4(xml, "2025-01-02", "acc", "url")[0]
    assert row.security_type == "DERIVATIVE" and row.transaction_type == "OTHER:F"
    assert row.price == 0 and row.total_value == 0
