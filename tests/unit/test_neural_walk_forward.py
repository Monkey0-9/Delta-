import numpy as np
import pytest

from finance_model.evaluation.neural_walk_forward import expanding_folds, forecast_metrics


def test_fold_targets_are_ordered_disjoint_and_exhaust_test_tail():
    folds = expanding_folds(103, folds=3, lookback=8, gap=2)
    assert len(folds) == 3
    for fold in folds:
        assert 8 < fold.train_end < fold.validation_start < fold.validation_end < fold.test_start < fold.test_end
        assert fold.validation_start - fold.train_end == 2
        assert fold.test_start - fold.validation_end == 2
    assert all(a.test_end == b.test_start for a, b in zip(folds, folds[1:]))
    assert folds[-1].test_end == 103
    assert folds[1].train_end > folds[0].train_end


@pytest.mark.parametrize("kwargs", [{"folds": 0}, {"folds": True}, {"gap": -1},
                                    {"lookback": 100}, {"folds": 99}])
def test_invalid_fold_geometry_rejected(kwargs):
    with pytest.raises(ValueError):
        expanding_folds(80, **kwargs)


def test_persistence_metrics_and_zero_baseline_are_honest():
    result = forecast_metrics([1, 2], [2, 3], [1, 2])
    assert result["r2_vs_persistence"] == 0
    assert result["direction_accuracy"] == 0
    assert forecast_metrics([1, 1], [1, 1], [1, 1])["r2_vs_persistence"] is None
    with pytest.raises(ValueError):
        forecast_metrics([1], [1, 2], [1, 2])


def test_validation_context_respects_gap_and_train_only_scaler():
    pytest.importorskip("torch")
    from quant.forecasting.deep import NLinearForecaster

    series = 100 + np.arange(100) * .1 + np.sin(np.arange(100))
    model = NLinearForecaster(lookback=8, epochs=2).fit(
        series[:50], validation_series=series[55:70], validation_context=series[47:55])
    validation = model.predict_history(series[:70], start=55)
    assert np.mean((validation-series[55:70])**2) == pytest.approx(model.validation_mse_, rel=1e-5)
    assert model._mu == pytest.approx(series[:50].mean())
    with pytest.raises(ValueError, match="exactly lookback"):
        model.fit(series[:50], validation_series=series[55:70], validation_context=series[50:55])


def test_walk_forward_selection_cannot_see_last_test_targets():
    pytest.importorskip("torch")
    from finance_model.evaluation.neural_walk_forward import evaluate_series
    from quant.forecasting.deep import NLinearForecaster

    series = 100 + np.arange(90) * .1 + np.sin(np.arange(90))
    kwargs = {"folds": 3, "lookback": 8, "epochs": 1,
              "factories": {"nlinear": NLinearForecaster}}
    first = evaluate_series(series, **kwargs)
    test_start = first["folds"][-1]["bounds"]["test_start"]
    series[test_start:] += 1000
    second = evaluate_series(series, **kwargs)
    assert first["folds"][:-1] == second["folds"][:-1]
    for name in ("persistence", "nlinear"):
        assert first["folds"][-1]["scores"][name]["validation"] == second["folds"][-1]["scores"][name]["validation"]
    assert first["folds"][-1]["selected_on_validation"] == second["folds"][-1]["selected_on_validation"]
    assert first["aggregate"]["persistence"]["r2_vs_persistence"] == 0
    assert first["aggregate"]["nlinear"]["samples"] == sum(
        f["bounds"]["test_end"]-f["bounds"]["test_start"] for f in first["folds"])
    assert first["execution_eligible"] is False


def test_quarantined_dataset_cannot_produce_success_report(tmp_path, monkeypatch):
    import hashlib
    import json

    from scripts import evaluate_neural_walk_forward as runner

    dataset = tmp_path / "research.jsonl"
    dataset.write_text("fixture", encoding="utf-8")
    digest = hashlib.sha256(dataset.read_bytes()).hexdigest()
    dataset.with_suffix(".manifest.json").write_text(json.dumps({
        "dataset_sha256": digest,
        "instruments": {"CME:CL=F": {"status": "QUARANTINED", "reason": "unsupported prices"}},
    }), encoding="utf-8")
    monkeypatch.setattr(runner, "load_market_histories", lambda path: ({("CME", "CL=F"): []}, digest))
    def unexpected_training(*args, **kwargs):
        pytest.fail("Quarantined series must never reach training")
    monkeypatch.setattr(runner, "evaluate_series", unexpected_training)
    output = tmp_path / "result.json"
    with pytest.raises(ValueError, match="No eligible"):
        runner.evaluate_dataset(dataset, output)
    result = json.loads(output.read_text())
    assert result["status"] == "FAILED"
    assert result["excluded"] == {"CME:CL=F": "unsupported prices"}
    assert not result["instruments"]
    assert result["execution_eligible"] is False


def test_unknown_instrument_and_hash_mismatch_fail_before_training(tmp_path, monkeypatch):
    import json

    from scripts import evaluate_neural_walk_forward as runner

    dataset = tmp_path / "research.jsonl"
    dataset.write_text("fixture", encoding="utf-8")
    monkeypatch.setattr(runner, "load_market_histories", lambda path: ({("NYSE", "SPY"): []}, "observed"))
    output = tmp_path / "result.json"
    with pytest.raises(ValueError, match="Missing requested instruments"):
        runner.evaluate_dataset(dataset, output, instruments=["NYSE:MISSING"])
    dataset.with_suffix(".manifest.json").write_text(json.dumps({"dataset_sha256": "different"}), encoding="utf-8")
    with pytest.raises(ValueError, match="hash mismatch"):
        runner.evaluate_dataset(dataset, output)
    assert not output.exists()
