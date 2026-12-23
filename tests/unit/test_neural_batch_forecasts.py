"""Batch evaluation must preserve scalar predictions and causal target boundaries."""
import numpy as np
import pytest

pytest.importorskip("torch")

from quant.forecasting.deep import (
    GRUAttentionForecaster,
    LSTMForecaster,
    NLinearForecaster,
    TCNForecaster,
    TransformerForecaster,
)


@pytest.mark.parametrize("factory", [LSTMForecaster, TransformerForecaster,
                                     TCNForecaster, NLinearForecaster, GRUAttentionForecaster])
def test_batch_matches_scalar_and_ignores_future(factory):
    series = 100 + np.sin(np.arange(80) / 4) + np.arange(80) * .02
    model = factory(lookback=8, epochs=1).fit(series[:50], validation_series=series[50:60])
    expected = [model.predict_next(series[i-8:i]) for i in range(60, 80)]
    for size in (1, 7, 256):
        np.testing.assert_allclose(model.predict_history(series, start=60, batch_size=size),
                                   expected, rtol=1e-6, atol=1e-6)
    altered = series.copy()
    altered[67:] += 1000
    # Target 67 and everything later cannot affect predictions through target 67.
    np.testing.assert_array_equal(model.predict_history(altered, start=60)[:8],
                                  model.predict_history(series, start=60)[:8])
    assert model.predict_history(series, start=len(series)).shape == (0,)


def test_invalid_batches_fail_closed():
    model = NLinearForecaster(lookback=4, epochs=1)
    with pytest.raises(ValueError, match="not fitted"):
        model.predict_windows(np.ones((3, 4)))
    model.fit(np.arange(40, dtype=float))
    for size in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="batch_size"):
            model.predict_windows(np.ones((3, 4)), batch_size=size)
    for windows in (np.ones(4), np.ones((3, 5)), np.full((3, 4), np.nan)):
        with pytest.raises(ValueError):
            model.predict_windows(windows)
    for start in (3, 41, True, 4.5):
        with pytest.raises(ValueError, match="start"):
            model.predict_history(np.arange(40), start=start)
