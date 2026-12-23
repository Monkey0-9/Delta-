import numpy as np
import pandas as pd
import pytest

from quant.portfolio.optimizer import (
    Constraint,
    ConstraintType,
    CovarianceEstimator,
    View,
    BlackLittermanModel,
    OptimizationMethod,
    PortfolioOptimizer,
)


def test_mean_variance_reports_the_cost_used_by_its_objective():
    names = ["A", "B"]
    expected = pd.Series([0.08, 0.02], index=names)
    covariance = pd.DataFrame([[0.04, 0.0], [0.0, 0.04]], index=names, columns=names)
    previous = pd.Series([0.5, 0.5], index=names)
    rates = {"A": 0.01, "B": 0.02}

    result = PortfolioOptimizer(risk_aversion=3.0).optimize(
        expected, covariance, previous_weights=previous, transaction_costs=rates
    )

    traded = np.abs(result.weights.values - previous.values)
    expected_cost = float(traded @ np.array([rates[n] for n in names]))
    assert result.optimization_status == "success"
    assert result.transaction_costs == pytest.approx(expected_cost)
    assert result.turnover == pytest.approx(float(traded.sum() / 2))


def test_mean_variance_fails_closed_for_unimplemented_constraints():
    names = ["A", "B"]
    expected = pd.Series([0.08, 0.02], index=names)
    covariance = pd.DataFrame([[0.04, 0.0], [0.0, 0.04]], index=names, columns=names)
    constraint = Constraint(ConstraintType.MAX_POSITION, {"max": 0.4}, "cap each holding")

    with pytest.raises(NotImplementedError, match="max_position"):
        PortfolioOptimizer().optimize(expected, covariance, constraints=[constraint])


def test_mean_variance_rejects_invalid_transaction_cost_inputs():
    names = ["A", "B"]
    expected = pd.Series([0.08, 0.02], index=names)
    covariance = pd.DataFrame([[0.04, 0.0], [0.0, 0.04]], index=names, columns=names)
    previous = pd.Series([0.5, 0.5], index=names)

    with pytest.raises(ValueError, match="non-negative"):
        PortfolioOptimizer().optimize(
            expected, covariance, previous_weights=previous, transaction_costs={"A": -0.01}
        )


def test_optimizer_reorders_covariance_by_asset_label():
    expected = pd.Series([0.08, 0.02], index=["A", "B"])
    covariance = pd.DataFrame([[0.09, 0.0], [0.0, 0.01]],
                              index=["B", "A"], columns=["B", "A"])

    result = PortfolioOptimizer(method=OptimizationMethod.MINIMUM_VARIANCE).optimize(
        expected, covariance
    )

    assert result.optimization_status == "success"
    assert result.weights["A"] > result.weights["B"]


@pytest.mark.parametrize("matrix, message", [
    ([[0.1, 0.2], [0.0, 0.1]], "symmetric"),
    ([[0.1, 0.2], [0.2, 0.1]], "positive semidefinite"),
    ([[0.1, float("nan")], [float("nan"), 0.1]], "finite"),
])
def test_optimizer_rejects_invalid_covariance(matrix, message):
    expected = pd.Series([0.08, 0.02], index=["A", "B"])
    covariance = pd.DataFrame(matrix, index=expected.index, columns=expected.index)

    with pytest.raises(ValueError, match=message):
        PortfolioOptimizer().optimize(expected, covariance)


def test_optimizer_rejects_covariance_asset_mismatch():
    expected = pd.Series([0.08, 0.02], index=["A", "B"])
    covariance = pd.DataFrame(np.eye(2), index=["A", "C"], columns=["A", "C"])

    with pytest.raises(ValueError, match="labels must match"):
        PortfolioOptimizer().optimize(expected, covariance)


def test_exponentially_weighted_covariance_has_asset_labels_and_is_symmetric():
    returns = pd.DataFrame(np.random.default_rng(22).normal(size=(80, 3)),
                           columns=["A", "B", "C"])
    covariance = CovarianceEstimator.exponential_weighted(returns, span=20)

    assert list(covariance.index) == ["A", "B", "C"]
    assert list(covariance.columns) == ["A", "B", "C"]
    assert np.allclose(covariance.values, covariance.values.T)
    assert np.linalg.eigvalsh(covariance.values).min() >= -1e-12


def test_maximum_diversification_returns_valid_long_only_weights():
    names = ["A", "B", "C"]
    covariance = pd.DataFrame([[0.04, 0.006, 0.0],
                               [0.006, 0.01, 0.0],
                               [0.0, 0.0, 0.0225]], index=names, columns=names)
    expected = pd.Series([0.0, 0.0, 0.0], index=names)

    result = PortfolioOptimizer(method=OptimizationMethod.MAXIMUM_DIVERSIFICATION).optimize(
        expected, covariance
    )

    assert result.optimization_status == "success"
    assert result.constraints_satisfied
    assert result.weights.sum() == pytest.approx(1.0)
    assert (result.weights >= 0).all()
    assert result.metadata["diversification_ratio"] >= 1.0


def test_cvar_method_explains_missing_scenario_input():
    expected = pd.Series([0.08, 0.02], index=["A", "B"])
    covariance = pd.DataFrame(np.eye(2) * 0.04, index=expected.index, columns=expected.index)

    with pytest.raises(ValueError, match="return-scenario matrix"):
        PortfolioOptimizer(method=OptimizationMethod.CVAR).optimize(expected, covariance)


def test_cvar_hedges_opposing_scenarios_and_aligns_assets():
    returns = pd.Series([0.01, 0.01], index=["A", "B"])
    scenarios = pd.DataFrame({"B": [0.1, -0.1], "A": [-0.1, 0.1]})
    result = PortfolioOptimizer(method=OptimizationMethod.CVAR).optimize(
        returns, scenario_returns=scenarios, confidence=0.95)
    assert result.weights["A"] == pytest.approx(0.5)
    assert result.weights["B"] == pytest.approx(0.5)
    assert result.metadata["cvar_loss"] == pytest.approx(0.0, abs=1e-10)


def test_cvar_fractional_tail_mass():
    result = PortfolioOptimizer(method=OptimizationMethod.CVAR).optimize(
        pd.Series([0.0], index=["A"]),
        scenario_returns=pd.DataFrame({"A": [-0.3, -0.2, 0.1]}), confidence=0.5)
    assert result.metadata["cvar_loss"] == pytest.approx((0.3 + 0.5 * 0.2) / 1.5)


def test_black_litterman_relative_view_is_group_minus_complement():
    assets = ["A", "B"]
    prior = pd.Series([0.02, 0.02], index=assets)
    covariance = pd.DataFrame([[0.04, 0.0], [0.0, 0.04]], index=assets, columns=assets)
    model = BlackLittermanModel(risk_aversion=2.0, tau=0.05)

    posterior, posterior_cov = model.blend_views(
        prior, [View(assets=["A"], view_return=0.04, confidence=1.0,
                    view_type="relative")], covariance
    )

    assert posterior["A"] - posterior["B"] == pytest.approx(0.04, abs=1e-8)
    assert np.linalg.eigvalsh(posterior_cov.values).min() >= -1e-12


def test_black_litterman_rejects_unknown_assets_and_handles_no_views():
    prior = pd.Series([0.02, 0.01], index=["A", "B"])
    covariance = pd.DataFrame(np.eye(2) * 0.03, index=prior.index, columns=prior.index)
    model = BlackLittermanModel()
    same_prior, prior_cov = model.blend_views(prior, [], covariance)
    assert same_prior.equals(prior)
    assert np.allclose(prior_cov.values, covariance.values * model.tau)
    with pytest.raises(ValueError, match="unknown assets"):
        model.blend_views(prior, [View(["MISSING"], 0.1, 0.8)], covariance)

