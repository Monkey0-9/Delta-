"""Trading horizons and research defaults, independent of execution permissions.

Profiles are preferences, not validated strategies or scheduled exits. In
particular, selecting an intraday profile must never relabel daily-bar data.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class TradingStyle:
    key: str
    holding_period: str
    history_days: int
    forward_days: int
    algo: str
    research_focus: str
    requires_intraday: bool = False


STYLES = {
    p.key: p for p in (
        TradingStyle("scalping", "seconds to minutes", 5, 1, "vwap",
                     "spread, depth, fees, latency and tick replay", True),
        TradingStyle("intraday", "within one exchange session", 30, 1, "vwap",
                     "session VWAP, liquidity, slippage and session-close exits", True),
        TradingStyle("swing", "days to weeks", 365, 5, "momentum",
                     "momentum, mean reversion, events and overnight gaps"),
        TradingStyle("positional", "weeks to months", 730, 20, "momentum",
                     "trend, macro regimes, factors and concentration"),
        TradingStyle("investment", "months to years", 1825, 60, "momentum",
                     "fundamentals, valuation, diversification and rebalancing"),
    )
}

_ALIASES = {
    "scalp": "scalping", "sclap": "scalping", "day": "intraday",
    "daytrade": "intraday", "traday": "intraday", "day-trading": "intraday",
    "position": "positional", "invest": "investment", "investing": "investment",
    "long-term": "investment",
}

# A method is orthogonal to holding period; derivatives are instruments, not
# strategies. Selection never implies execution readiness.
METHODS = {
    "quant": "Statistical signals, factors and out-of-sample evidence",
    "momentum": "Trend strength, continuation, turnover and reversal risk",
    "fundamental": "Point-in-time company/economic data and valuation",
    "algorithmic": "Rule-based strategy research; execution requires validated deployment",
}
INSTRUMENTS = {
    "equity": "Existing equity order path; all broker and safety gates apply",
    "options": "UNAVAILABLE execution: needs identified contract, expiry, strike, multiplier, chain and Greeks",
    "futures": "UNAVAILABLE execution: needs identified contract, expiry, multiplier, margin and roll policy",
}


def get_method(name: str) -> str:
    key = {"algo": "algorithmic", "fundamentals": "fundamental"}.get(name.lower(), name.lower())
    if key not in METHODS:
        raise ValueError(f"choose a method: {', '.join(METHODS)}")
    return key


def get_instrument(name: str) -> str:
    key = {"stock": "equity", "stocks": "equity", "option": "options", "future": "futures"}.get(name.lower(), name.lower())
    if key not in INSTRUMENTS:
        raise ValueError(f"choose an instrument: {', '.join(INSTRUMENTS)}")
    return key


def get_style(name: str) -> TradingStyle:
    key = name.strip().lower()
    key = _ALIASES.get(key, key)
    if key not in STYLES:
        raise ValueError(f"unknown trading style {name!r}; choose {', '.join(STYLES)}")
    return STYLES[key]


def require_daily_compatible(style: TradingStyle) -> None:
    if style.requires_intraday:
        raise ValueError(
            f"{style.key} requires intraday/tick data and session-aware validation. "
            "The current terminal data router supplies daily bars only. "
            "Intraday quant results, backtests and order submission are UNAVAILABLE."
        )


def capability_report(style: str, method: str, instrument: str) -> dict:
    """Report implementation limits; never infer readiness from a preference."""
    profile = get_style(style)
    method, instrument = get_method(method), get_instrument(instrument)
    blockers = []
    if profile.requires_intraday:
        blockers.append("Intraday/tick feed, session validation and enforced close-out are missing")
    if instrument != "equity":
        blockers.append(INSTRUMENTS[instrument])
    training_blockers = list(blockers)
    if method == "fundamental":
        training_blockers.append("PIT historical statements/releases and a fundamental training pipeline are missing")
    gaps = [
        "Scalping/intraday execution and same-session close-out",
        "Options/futures contract data, risk, margin and broker routing",
        "Fundamental model training with historical PIT data",
        "Production strategy validation, paper/shadow evidence and deployment",
    ]
    return {
        "complete": not gaps,
        "selection": {"style": profile.key, "method": method, "instrument": instrument},
        "selection_is_authorization": False,
        "daily_research": "UNAVAILABLE" if blockers else "IMPLEMENTED_REQUIRES_DATA",
        "training": "UNAVAILABLE" if training_blockers else "IMPLEMENTED_RESEARCH_ONLY",
        "order_path": "UNAVAILABLE" if blockers else "EXISTING_EQUITY_PATH_REQUIRES_ALL_GATES",
        "execution_blockers": blockers,
        "training_blockers": training_blockers,
        "remaining_requirements": gaps,
        "performance_certification": "UNVERIFIED; no accuracy or institutional-ranking guarantee",
    }
