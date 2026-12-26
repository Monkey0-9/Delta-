import unittest

import numpy as np

from finance_model.evaluation.market_model_harness import evaluate_market_models
from learning.adaptation.online_ensemble import OnlineForecastEnsemble
from quant.regime.hmm_enhanced import EnhancedHMM, EnhancedHMMParameters
from quant.regime.jump_model import StatisticalJumpModel
from quant.regime.regime_forecaster import RegimeForecaster


class CausalMarketModelTests(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(42)
        self.x = np.concatenate([rng.normal(-2, .2, 50), rng.normal(2, .2, 50),
                                 rng.normal(0, .2, 50)])

    def test_hmm_causal_prefix_and_refit(self):
        model = EnhancedHMM(EnhancedHMMParameters(random_state=7)).fit(self.x)
        a = model.predict_proba(self.x[:100])
        b = model.predict_proba(np.r_[self.x, 1000])
        np.testing.assert_allclose(a, b[:100], atol=1e-12)
        np.testing.assert_allclose(b.sum(axis=1), 1, atol=1e-12)
        np.testing.assert_allclose(model.fit(self.x).predict_proba(self.x[:100]), a)

    def test_hmm_rejects_unfitted_and_invalid(self):
        model = EnhancedHMM()
        with self.assertRaises(RuntimeError):
            model.predict_proba(self.x)
        with self.assertRaises(ValueError):
            model.fit([1, 2, np.nan])

    def test_multivariate_facade_prefix(self):
        x = np.column_stack([self.x, self.x ** 2])
        model = RegimeForecaster().fit(x)
        np.testing.assert_allclose(model.probability(x[:80]), model.probability(x)[:80])

    def test_jump_prefix_repeatability(self):
        model = StatisticalJumpModel(penalty=2).fit(self.x)
        a = model.predict(self.x)
        np.testing.assert_array_equal(a, model.predict(np.r_[self.x, 1000])[:len(a)])
        np.testing.assert_array_equal(a, model.fit(self.x).predict(self.x))
        self.assertEqual(len(np.unique(a)), 3)

    def test_jump_rejects_invalid(self):
        with self.assertRaises(ValueError):
            StatisticalJumpModel(penalty=-1)
        with self.assertRaises(ValueError):
            StatisticalJumpModel().fit([1, 1, 1, 1])

    def test_online_ensemble_updates_only_after_outcome(self):
        ensemble = OnlineForecastEnsemble(["good", "bad"], loss_scale=1)
        self.assertEqual(ensemble.forecast(1, {"good": 1, "bad": -1}), 0)
        with self.assertRaises(ValueError):
            ensemble.observe(1, 1, available_index=0)
        with self.assertRaises(ValueError):
            ensemble.forecast(2, {"good": 1, "bad": -1})
        self.assertEqual(ensemble.weights["good"], .5)
        ensemble.observe(1, 1, available_index=1)
        self.assertGreater(ensemble.weights["good"], .5)
        self.assertGreater(ensemble.forecast(2, {"good": 1, "bad": -1}), 0)

    def test_online_ensemble_prefix_invariance(self):
        def replay(outcomes):
            ensemble = OnlineForecastEnsemble(["a", "b"], loss_scale=1)
            predictions = []
            for i, actual in enumerate(outcomes):
                predictions.append(ensemble.forecast(i, {"a": 1, "b": -1}))
                ensemble.observe(i, actual, available_index=i)
            return predictions
        self.assertEqual(replay([1, -1, 1]), replay([1, -1, 1, -100])[:3])

    def test_future_test_mutation_does_not_change_selection(self):
        prices = 100 * np.exp(np.cumsum(self.x / 200))
        a = evaluate_market_models(prices, folds=2, lookback=10)
        boundary = a["folds"][-1]["bounds"]["test_start"]
        mutated = prices.copy()
        mutated[boundary:] *= 2
        b = evaluate_market_models(mutated, folds=2, lookback=10)
        self.assertEqual(a["folds"][0], b["folds"][0])
        self.assertEqual(a["folds"][-1]["selected_on_validation"],
                         b["folds"][-1]["selected_on_validation"])
        for name in a["folds"][-1]["scores"]:
            self.assertEqual(a["folds"][-1]["scores"][name]["validation"],
                             b["folds"][-1]["scores"][name]["validation"])
        self.assertFalse(b["execution_eligible"])
        self.assertFalse(b["promotion_eligible"])


if __name__ == "__main__":
    unittest.main()
