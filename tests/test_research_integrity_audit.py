import numpy as np
import pandas as pd
import pytest
from research.real_loop.portfolio_risk import optimize, evaluate_risk, pre_trade_check, _cap

def covariance():
    return pd.DataFrame(np.diag([.25, 1., 1.]), index=list('ABC'), columns=list('ABC'))

@pytest.mark.parametrize('bad', [float('nan'), float('inf'), -0.1])
def test_optimizer_rejects_invalid_cap(bad):
    with pytest.raises(ValueError):
        optimize({}, covariance(), max_weight=bad)

def test_optimizer_rejects_covariance_label_mismatch():
    cov = covariance()
    cov.index = list('BAC')
    with pytest.raises(ValueError, match='covariance'):
        optimize({}, cov, max_weight=.5)

@pytest.mark.parametrize('bad', [float('nan'), float('inf')])
def test_optimizer_rejects_nonfinite_covariance(bad):
    cov = covariance()
    cov.iloc[0, 0] = bad
    with pytest.raises(ValueError):
        optimize({}, cov, max_weight=.5)

def test_optimizer_output_preserves_cap_without_rounding_up():
    result = optimize({}, covariance(), max_weight=.333336, method='risk_parity_inv')
    assert max(result.weights.values()) <= .333336
    assert sum(result.weights.values()) == pytest.approx(1., abs=1e-12)

@pytest.mark.parametrize('bad', [float('nan'), float('inf')])
def test_risk_rejects_unknown_returns(bad):
    with pytest.raises(ValueError):
        evaluate_risk({'A': 1.}, pd.DataFrame({'A': [.01, bad, .02]}))

def test_risk_rejects_unobserved_position():
    with pytest.raises(ValueError):
        evaluate_risk({'MISSING': 1.}, pd.DataFrame({'A': [.01, .02]}))

def test_drawdown_includes_initial_capital():
    result = evaluate_risk({'A': 1.}, pd.DataFrame({'A': [-.3, .1]}), max_hhi=1., max_var_pct=1.)
    assert result.max_drawdown == pytest.approx(-.3)
    assert result.kill_switch

def test_market_portfolio_beta_is_one():
    returns = pd.DataFrame({'A': np.arange(10)/100, 'B': np.arange(10)/100})
    result = evaluate_risk({'A': .5, 'B': .5}, returns, max_hhi=1.)
    assert result.beta_mkt == pytest.approx(1.)

def test_pretrade_nan_weight_is_rejected():
    risk = evaluate_risk({'A': .1}, pd.DataFrame({'A': [.01, .02]}))
    allowed, _ = pre_trade_check('A', float('nan'), risk, 1000000., 100.)
    assert not allowed
