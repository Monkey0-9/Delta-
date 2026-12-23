import numpy as np
import pytest

pytest.importorskip("torch")

from quant.forecasting.deep import (
    TransformerForecaster, LSTMForecaster, TCNForecaster,
    NLinearForecaster, GRUAttentionForecaster,
)
from scripts.train_all_models_week import _save_torch_checkpoint, restore_neural_checkpoint


@pytest.mark.parametrize("factory", [TransformerForecaster, LSTMForecaster, TCNForecaster,
                                     NLinearForecaster, GRUAttentionForecaster])
def test_trained_checkpoint_restores_forecasts(tmp_path, factory):
    series = 100 + np.arange(60) * 0.1 + np.sin(np.arange(60))
    model = factory(lookback=5, epochs=1).fit(series[:40], validation_series=series[40:50])
    prediction = model.predict_next(series[-5:])
    path = tmp_path / "model.pt"
    _save_torch_checkpoint(model, path)
    restored = restore_neural_checkpoint(factory(lookback=5, epochs=1), path)
    assert restored.predict_next(series[-5:]) == pytest.approx(prediction, abs=1e-8)
    with pytest.raises(ValueError, match="class/lookback"):
        restore_neural_checkpoint(factory(lookback=6, epochs=1), path)
