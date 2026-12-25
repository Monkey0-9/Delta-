"""Style selection must route research without granting execution permission."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from delta_os.repl import Terminal, _load_session
from delta_os.trading_styles import STYLES, get_style


@pytest.fixture
def term(monkeypatch, tmp_path):
    from delta_os import safety
    monkeypatch.setattr(safety, "_session_path", lambda: tmp_path / "session.json")
    return Terminal(safety=SimpleNamespace(mode="HALTED", kill=Mock(active=True)),
                    data=Mock(), brain=Mock(), router=Mock())


@pytest.mark.parametrize("name", list(STYLES))
def test_select_and_persist_without_unlocking(term, name):
    output, _ = term.handle(f"/style {name}")
    assert f"Trading style: {name}" in output
    assert term.trading_style == name
    assert term.safety.mode == "HALTED"
    assert term.safety.kill.active
    term.trading_style = "swing"
    _load_session(term)
    assert term.trading_style == name


@pytest.mark.parametrize("alias,expected", [("sclap", "scalping"), ("traday", "intraday"),
                                           ("investing", "investment"), ("position", "positional")])
def test_aliases(alias, expected):
    assert get_style(alias).key == expected


def test_invalid_selection_preserves_style(term):
    assert term.handle("/style typo")[0].startswith("usage:")
    assert term.trading_style == "swing"


def test_invalid_saved_style_does_not_skip_halt_restore(term):
    from delta_os import safety
    safety._session_path().write_text(json.dumps({"trading_style": "invalid", "safety_mode": "HALTED"}))
    term.safety = SimpleNamespace(mode="MANUAL", kill=Mock())
    with pytest.warns(UserWarning, match="Invalid saved"):
        _load_session(term)
    assert term.safety.mode == "HALTED"
    term.safety.kill.activate.assert_called_once()


@pytest.mark.parametrize("style", ["scalping", "intraday"])
@pytest.mark.parametrize("command", ["/quant AAPL", "/backtest AAPL", "/research AAPL"])
def test_daily_data_never_used_as_intraday(term, style, command):
    term.trading_style = style
    assert "UNAVAILABLE" in term.handle(command)[0]
    term.data.quote.assert_not_called()


def test_intraday_order_blocked_before_io(term):
    term.trading_style = "scalping"
    term.safety.mode = "MANUAL"
    term.safety.kill.active = False
    assert term.handle("/trade AAPL buy 1 --yes")[0].startswith("BLOCKED:")
    term.data.quote.assert_not_called()
    term.router.current.assert_not_called()


def test_research_routes_fundamentals_and_quant(term, monkeypatch):
    term.trading_style = "investment"
    quant, fundamental = Mock(return_value="quant data"), Mock(return_value="fundamental data")
    monkeypatch.setattr(term, "_c_quant", quant)
    monkeypatch.setattr(term, "_c_fundamental", fundamental)
    output = term.handle("/research aapl")[0]
    quant.assert_called_once_with(["AAPL"])
    fundamental.assert_called_once_with(["AAPL"])
    assert "quant data" in output and "fundamental data" in output
    term.router.current.assert_not_called()


@pytest.mark.parametrize("style", list(STYLES))
def test_algo_uses_style_default(term, style):
    term.trading_style = style
    term.brain.generate_algo_code.return_value = "template"
    assert "RESEARCH TEMPLATE" in term.handle("/algo")[0]
    term.brain.generate_algo_code.assert_called_once_with(strategy_type=STYLES[style].algo)


def test_unknown_algo_does_not_silently_generate_momentum(term):
    assert term.handle("/algo typo")[0].startswith("usage:")
    term.brain.generate_algo_code.assert_not_called()


@pytest.mark.parametrize("style", ["swing", "positional", "investment"])
def test_backtest_passes_style_horizon(term, monkeypatch, style):
    import pandas as pd

    from research.real_loop import features, walkforward
    term.trading_style = style
    frame = pd.DataFrame({"close": [10, 11, 12]})
    term.data.quote.return_value = SimpleNamespace(
        frame=frame, provenance=SimpleNamespace(tier="TIER1", badge="LIVE"))
    monkeypatch.setattr(features, "compute_features", Mock(return_value=frame))
    wf = Mock(return_value={"folds": [], "oos_total_net": 0, "gate": {"pass": False}})
    monkeypatch.setattr(walkforward, "walk_forward", wf)
    output = term.handle("/research AAPL backtest")[0]
    assert "feature-blend benchmark" in output
    assert wf.call_args.kwargs["fwd_days"] == STYLES[style].forward_days
    term.data.quote.assert_called_once_with("AAPL", days=STYLES[style].history_days)


def test_statarb_template_can_update():
    from delta_os.brain import DeltaBrain
    namespace = {}
    exec(DeltaBrain().generate_algo_code("statarb"), namespace)
    signal = namespace["KalmanPairsTrader"]("A", "B").update(100, 50)
    assert signal.asset_y == "A"


@pytest.mark.parametrize("style,key", [("scalping", "today"), ("intraday", "today"),
                                      ("swing", "week"), ("positional", "month"),
                                      ("investment", "year")])
def test_conversation_horizon(style, key):
    from trader.horizon import HorizonSelector
    assert HorizonSelector().select(style).key == key


def test_bridge_reports_missing_intraday_capability(term):
    from delta_os.bridge import DeltaBridge
    bridge = object.__new__(DeltaBridge)
    bridge.term = term
    bridge.dispatch("/style intraday")
    assert bridge.dispatch("/research AAPL")["status"] == "unavailable"


def test_method_instrument_and_style_are_independent_and_persist(term):
    term.handle("/style positional")
    term.handle("/method momentum")
    term.handle("/instrument futures")
    term.trading_method, term.trading_instrument = "quant", "equity"
    _load_session(term)
    assert (term.trading_style, term.trading_method, term.trading_instrument) == ("positional", "momentum", "futures")
    assert term.safety.mode == "HALTED"


@pytest.mark.parametrize("instrument", ["options", "futures"])
@pytest.mark.parametrize("command", ["/trade SPY buy 1 --yes", "/quant SPY", "/backtest SPY", "/train SPY", "/research SPY", "/algo"])
def test_derivatives_do_not_fall_through_to_equity(term, instrument, command):
    term.trading_instrument = instrument
    term.safety.mode = "MANUAL"
    term.safety.kill.active = False
    assert term.handle(command)[0].startswith("BLOCKED:")
    term.data.quote.assert_not_called()
    term.router.current.assert_not_called()


def test_fundamental_method_does_not_claim_price_only_training(term):
    term.handle("/method fundamental")
    for command in ("/train SPY", "/backtest SPY", "/algo"):
        assert "UNAVAILABLE" in term.handle(command)[0]
    term.data.quote.assert_not_called()


def test_algorithmic_method_does_not_arm_auto(term):
    term.handle("/method algorithmic")
    assert term.safety.mode == "HALTED"


def test_capabilities_do_not_claim_completion_or_authorize_orders(term):
    from delta_os.trading_styles import capability_report
    report = capability_report("swing", "quant", "equity")
    assert report["complete"] is False
    assert report["selection_is_authorization"] is False
    assert report["remaining_requirements"]
    assert "REQUIRES_ALL_GATES" in report["order_path"]
    assert "INCOMPLETE" in term.handle("/capabilities")[0]
    assert term.safety.mode == "HALTED"


@pytest.mark.parametrize("style,method,instrument", [
    ("scalping", "momentum", "equity"), ("intraday", "quant", "equity"),
    ("swing", "quant", "options"), ("positional", "algorithmic", "futures"),
    ("investment", "fundamental", "equity"),
])
def test_capability_training_blockers_match_enforced_limits(style, method, instrument):
    from delta_os.trading_styles import capability_report
    report = capability_report(style, method, instrument)
    assert report["training"] == "UNAVAILABLE"
    assert report["training_blockers"]


@pytest.fixture
def cli(term):
    from trader.opencode_terminal import OpenCodeTerminal, TerminalState
    terminal = object.__new__(OpenCodeTerminal)
    terminal._os = term
    terminal._state = TerminalState()
    terminal._commands = terminal._build_commands()
    return terminal


def test_installed_cli_exposes_profiles_and_training(cli, term):
    assert "Trading style: positional" in cli.handle("/style positional")[0]
    assert "Method: momentum" in cli.handle("/method momentum")[0]
    assert "Instrument: futures" in cli.handle("/instrument futures")[0]
    assert "INCOMPLETE" in cli.handle("/capabilities")[0]
    assert cli.handle("/train")[0].startswith("usage:")
    assert term.safety.mode == "HALTED"


def test_installed_cli_research_routes_to_research_not_report(cli, term, monkeypatch):
    research = Mock(return_value="research result")
    monkeypatch.setattr(term, "_c_research", research)
    assert cli.handle("/research SPY quant")[0] == "research result"
    research.assert_called_once_with(["SPY", "quant"])


def test_installed_cli_has_no_fabricated_agent_or_jobs(cli, term):
    term.brain.chat.return_value = "UNAVAILABLE: provider offline"
    assert cli.handle("/finance-agent assess trend")[0] == "UNAVAILABLE: provider offline"
    term.brain.chat.assert_called_once_with("assess trend")
    output = cli.handle("/automation")[0]
    assert "mode=HALTED" in output
    assert "UNAVAILABLE [SOURCE/no-scheduler]" in output
    assert "Morning portfolio review" not in output


def test_installed_cli_empty_backtest_does_not_fetch_default_symbol(cli, term):
    assert cli.handle("/backtest")[0].startswith("usage:")
    term.data.quote.assert_not_called()


def test_cli_kill_requires_exact_confirmation_and_reports_errors(cli, term, monkeypatch):
    backend = Mock(return_value=("ERROR: enforcer unavailable", False))
    monkeypatch.setattr(term, "handle", backend)
    assert "KILL SWITCH ARMED" in cli.handle("/kill unconfirmed")[0]
    backend.assert_not_called()
    assert cli.handle("/kill CONFIRM")[0].startswith("KILL FAILED:")
    backend.return_value = ("KILLED: cancel-all confirmed", False)
    term.safety.mode = "MANUAL"
    assert cli.handle("/kill CONFIRM")[0].startswith("KILL FAILED:")
    term.safety.mode = "HALTED"
    term.safety.kill.active = True
    assert "EXECUTION HALTED" in cli.handle("/kill CONFIRM")[0]


def test_cli_mode_does_not_change_on_runtime_refusal(cli, term, monkeypatch):
    original = cli._state.execution_mode
    monkeypatch.setattr(term, "handle", Mock(return_value=("BLOCKED: HALTED", False)))
    assert cli.handle("/mode autonomous")[0] == "BLOCKED: HALTED"
    assert cli._state.execution_mode == original


@pytest.mark.parametrize("tier", ["TIER3-CACHE", "TIER3-SYNTH", "UNKNOWN"])
def test_backtest_requires_fresh_market_provenance(term, monkeypatch, tier):
    from research.real_loop import features

    term.data.quote.return_value = SimpleNamespace(
        provenance=SimpleNamespace(tier=tier, badge="[TEST]"))
    compute = Mock()
    monkeypatch.setattr(features, "compute_features", compute)
    assert "UNAVAILABLE" in term.handle("/backtest SPY")[0]
    compute.assert_not_called()


def test_backtest_feature_cache_tracks_changed_history(term, monkeypatch):
    import pandas as pd
    from research.real_loop import features, walkforward

    first = pd.DataFrame({"close": [100., 101., 102.]})
    second = pd.DataFrame({"close": [100., 101., 103.]})
    compute = Mock(return_value=first)
    monkeypatch.setattr(features, "compute_features", compute)
    monkeypatch.setattr(walkforward, "walk_forward", Mock(return_value={
        "folds": [], "oos_total_net": 0, "gate": {"pass": False}}))
    for frame in (first, second):
        term.data.quote.return_value = SimpleNamespace(
            frame=frame, provenance=SimpleNamespace(tier="TIER1", badge=""))
        assert "RESEARCH ONLY" in term.handle("/backtest SPY")[0]
    assert compute.call_args_list[0].args[2] != compute.call_args_list[1].args[2]
