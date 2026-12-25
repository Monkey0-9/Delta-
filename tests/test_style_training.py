"""Causal boundaries and honest research metrics; all fixtures are synthetic."""
import numpy as np
import pytest

from research.style_training import _features, _metrics, train_series


def prices(n=1500):
    return 100*np.exp(np.cumsum(np.random.default_rng(42).normal(.0002, .01, n)))


@pytest.mark.parametrize("horizon", [1, 5, 20, 60])
def test_purged_boundaries_and_nonoverlapping_holdout(horizon):
    result = train_series(prices(4000), horizon=horizon)
    split = result["split"]
    assert split["train_last_label_end"] < split["validation_start"]
    assert split["refit_last_label_end"] < split["test_start"]
    assert np.all(np.diff(split["test_indices"]) == horizon)
    assert result["execution_eligible"] is False
    assert 0 <= result["test"]["direction_accuracy"] <= 1
    assert len(result["validation_mse"]) == 2


def test_test_prices_cannot_change_fitted_model_or_selection():
    px = prices()
    first = train_series(px, horizon=5)
    altered = px.copy()
    altered[int(len(px)*.8):] *= np.linspace(1, 2, len(px)-int(len(px)*.8))
    second = train_series(altered, horizon=5)
    assert first["model"] == second["model"]
    assert first["selected_model"] == second["selected_model"]
    assert first["validation_mse"] == second["validation_mse"]
    assert first["test"] != second["test"]


def test_features_use_no_future_observations():
    px = prices()
    np.testing.assert_array_equal(_features(px[:500]), _features(px)[:480])


def test_costs_reduce_return_and_no_trade_is_zero():
    actual = np.array([.01, -.02, .04])
    zero_cost = _metrics(np.ones(3), actual, 0)
    cost = _metrics(np.ones(3), actual, 10)
    assert cost["net_return_proxy"] < zero_cost["net_return_proxy"]
    cash = _metrics(-np.ones(3), actual, 10)
    assert cash["net_return_proxy"] == 0
    assert cash["active_periods"] == 0


@pytest.mark.parametrize("values", [[1, float("nan")], [1, -2], [1]*10])
def test_bad_or_short_data_refused(values):
    with pytest.raises(ValueError):
        train_series(values, horizon=5)


@pytest.mark.parametrize("cost", [-1, float("nan"), float("inf"), 101])
def test_invalid_costs_refused(cost):
    with pytest.raises(ValueError):
        train_series(prices(), horizon=5, costs_bps=cost)


@pytest.fixture
def dataset(tmp_path):
    import hashlib
    import json
    from datetime import datetime, timedelta, timezone
    path = tmp_path / "fixture.jsonl"
    start = datetime(2020, 1, 1, tzinfo=timezone.utc)
    rows = []
    for i, price in enumerate(prices(400)):
        stamp = (start + timedelta(days=i)).isoformat()
        rows.append({"venue": "TEST", "instrument_id": "FIXTURE", "currency": "USD",
                     "source_id": "test-fixture", "source_version": "1", "source_hash": "fixture",
                     "event_time": stamp, "published_time": stamp, "available_time": stamp,
                     "decision_time": stamp, "close": float(price), "point_in_time_verified": False})
    path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    manifest = {"dataset_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "instruments": {"TEST:FIXTURE": {"status": "FETCHED"}},
                "point_in_time_verified": False, "timestamp_quality": "TEST_FIXTURE"}
    path.with_suffix(".manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return path, manifest


def test_dataset_provenance_is_preserved(dataset):
    from research.style_training import train_dataset
    path, manifest = dataset
    report = train_dataset(path, "TEST:FIXTURE", "swing")
    assert report["dataset_sha256"] == manifest["dataset_sha256"]
    assert report["point_in_time_verified"] is False
    assert report["execution_eligible"] is False


@pytest.mark.parametrize("failure", ["hash", "quarantine", "missing_manifest", "missing_symbol"])
def test_invalid_dataset_refused(dataset, failure):
    import json

    from research.style_training import train_dataset
    path, manifest = dataset
    if failure == "hash":
        manifest["dataset_sha256"] = "incorrect"
    if failure == "quarantine":
        manifest["instruments"]["TEST:FIXTURE"]["status"] = "QUARANTINED"
    path.with_suffix(".manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if failure == "missing_manifest":
        path.with_suffix(".manifest.json").unlink()
    with pytest.raises(ValueError):
        train_dataset(path, "MISSING" if failure == "missing_symbol" else "FIXTURE", "swing")


def test_saved_parameters_reproduce_predictions():
    px = prices()
    report = train_series(px, horizon=5)
    model = report["model"]
    indices = np.asarray(report["split"]["test_indices"])
    features = _features(px)[indices-20]
    pred = ((features - model["mean"]) / model["scale"]) @ model["coefficients"] + model["intercept"]
    actual = px[indices+5] / px[indices] - 1
    assert _metrics(pred, actual, 10) == report["test"]


def test_terminal_training_saves_evidence_with_no_promotion(dataset, monkeypatch, tmp_path):
    import json

    from delta_os.repl import Terminal

    monkeypatch.setenv("DELTA_HOME", str(tmp_path / "runtime"))
    terminal = object.__new__(Terminal)
    path, _ = dataset
    output = terminal._c_train(["FIXTURE", f'"{path}"'])
    assert "execution ineligible" in output
    saved = list((tmp_path / "runtime" / "research" / "style_training").glob("*.json"))
    assert len(saved) == 1
    report = json.loads(saved[0].read_text())
    assert report["execution_eligible"] is False
    assert "coefficients" in report["model"]
