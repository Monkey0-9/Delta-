"""Behavioral regression tests for sequence training and response-only SFT."""
import json

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from quant.forecasting.deep import LSTMForecaster, TransformerForecaster  # noqa: E402
from quant.forecasting.models import ARModel  # noqa: E402


@pytest.mark.parametrize("factory", [LSTMForecaster, TransformerForecaster])
def test_neural_validation_checkpoint_and_train_only_scaler(factory):
    series = np.sin(np.arange(80) / 6) + np.arange(80) / 100
    model = factory(lookback=8, epochs=4, batch_size=12, patience=2).fit(series)
    train_end = int(len(series) * .8)
    assert model._mu == pytest.approx(series[:train_end].mean())
    assert model._sd == pytest.approx(series[:train_end].std())
    errors = [(model.predict_next(series[:i]) - series[i]) ** 2 for i in range(train_end, len(series))]
    assert np.mean(errors) == pytest.approx(model.validation_mse_, rel=1e-5)
    assert model.best_epoch_ == min(model.history_, key=lambda row: row["validation_mse"])["epoch"]
    assert model.predict_next(series) == model.predict_next(series)


@pytest.mark.parametrize("factory", [LSTMForecaster, TransformerForecaster])
def test_neural_rejects_bad_data_and_failed_refit_invalidates(factory):
    model = factory(lookback=4, epochs=1).fit(np.arange(30, dtype=float))
    for bad in ([1, np.nan, 3], [1, np.inf, 3], [[1, 2], [3, 4]]):
        with pytest.raises(ValueError):
            model.predict_next(bad)
    with pytest.raises(ValueError):
        model.fit(np.ones(30))
    with pytest.raises(ValueError, match="not fitted"):
        model.predict_next(np.arange(10))
    with pytest.raises(ValueError):
        factory(epochs=0)


def test_transformer_distinguishes_temporal_permutations():
    model = TransformerForecaster(lookback=6, d_model=9, nhead=3, epochs=1)
    model._mode(False)
    # Same final observation, same preceding values, different order.
    with torch.no_grad():
        a = model._forward(torch.tensor([[1., 2., 3., 4., 5., 6.]]))
        b = model._forward(torch.tensor([[5., 4., 3., 2., 1., 6.]]))
    assert not torch.allclose(a, b, atol=1e-6)


def test_ar_prediction_uses_training_lag_order():
    rng = np.random.default_rng(7)
    series = rng.normal(size=100)
    model = ARModel(lags=3).fit(series)
    X, _ = ARModel.lag_matrix(np.append(series, 0), 3)
    assert model.predict_next(series) == pytest.approx(model._inner.predict(X[-1:])[0])


def test_research_split_excludes_duplicate_templates_and_targets():
    from scripts.train_full_project import build_research_splits

    splits, manifest = build_research_splits()
    assert manifest["duplicates_removed"] > 0
    assert sum(map(len, splits.values())) == manifest["unique_rows"]
    prompts = [{r["prompt"].split("### Input:")[0] for r in rows} for rows in splits.values()]
    targets = [{r["completion"] for r in rows} for rows in splits.values()]
    for groups in (prompts, targets):
        assert not groups[0] & groups[1]
        assert not groups[0] & groups[2]
        assert not groups[1] & groups[2]


def _tokenizer():
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace
    from transformers import PreTrainedTokenizerFast

    backend = Tokenizer(WordLevel({"[UNK]": 0, "[EOS]": 1, "prompt": 2,
                                  "answer": 3, "long": 4, "other": 5}, unk_token="[UNK]"))
    backend.pre_tokenizer = Whitespace()
    return PreTrainedTokenizerFast(tokenizer_object=backend, unk_token="[UNK]",
                                  eos_token="[EOS]", pad_token="[EOS]")


def test_response_mask_survives_padding_and_eos():
    from datasets import Dataset
    from transformers import DataCollatorForSeq2Seq

    from finance_model.training.qlora import _tokenize_dataset

    tokenizer = _tokenizer()
    ds = Dataset.from_list([{"prompt": "prompt", "completion": "answer"},
                            {"prompt": "long prompt", "completion": "long answer"}])
    encoded = _tokenize_dataset(ds, tokenizer, 16)
    batch = DataCollatorForSeq2Seq(tokenizer)(list(encoded))
    assert batch["labels"][0].tolist() == [-100, 3, 1, -100, -100]
    assert batch["labels"][1].tolist() == [-100, -100, 4, 3, 1]
    assert batch["attention_mask"][0].tolist() == [1, 1, 1, 0, 0]
    with pytest.raises(ValueError, match="No supervised"):
        _tokenize_dataset(ds.select([1]), tokenizer, 2)
    for row in ({"text": None}, {"prompt": "p", "completion": None}, {"text": " "}):
        with pytest.raises(ValueError):
            _tokenize_dataset(Dataset.from_list([row]), tokenizer, 16)


def test_real_local_lora_step_writes_finite_losses(tmp_path, monkeypatch):
    from datasets import Dataset
    from transformers import Qwen3Config, Qwen3ForCausalLM

    from finance_model.training import qlora

    monkeypatch.setattr(qlora, "cuda_available", lambda: False)
    base = tmp_path / "base"
    tokenizer = _tokenizer()
    tokenizer.save_pretrained(base)
    Qwen3ForCausalLM(Qwen3Config(vocab_size=6, hidden_size=16, intermediate_size=32,
                                num_hidden_layers=1, num_attention_heads=2,
                                num_key_value_heads=2, head_dim=8,
                                eos_token_id=1, pad_token_id=1)).save_pretrained(base)
    train = Dataset.from_list([{"prompt": "prompt", "completion": "answer"},
                               {"prompt": "long prompt", "completion": "long answer"}])
    heldout = Dataset.from_list([{"prompt": "other", "completion": "answer"}])
    test = Dataset.from_list([{"prompt": "other long", "completion": "long answer"}])
    output = tmp_path / "adapter"
    result = qlora.train_sft(str(base), train, str(output), max_steps=1,
                             max_seq_length=16, use_qlora=False, local_files_only=True,
                             eval_dataset=heldout, test_dataset=test)
    assert result["optimizer_steps"] == 1
    for metric in ("train_loss", "baseline_eval_loss", "eval_loss", "test_loss"):
        assert np.isfinite(result[metric])
    assert (output / "adapter_model.safetensors").exists()
    manifest = json.loads((output / "run_manifest.json").read_text())
    assert manifest["response_only_loss"] is True
    assert manifest["execution_eligible"] is False
    assert result["selection_metric"] == "validation_loss"
    assert result["best_checkpoint"] is not None
    assert result["best_validation_loss"] == pytest.approx(result["eval_loss"])


@pytest.mark.parametrize("pair", [("train", "validation"), ("train", "test"),
                                 ("validation", "test")])
def test_sft_rejects_overlapping_inputs_before_model_load(tmp_path, monkeypatch, pair):
    from datasets import Dataset

    from finance_model.training import qlora

    rows = {name: [{"prompt": name, "completion": "answer"}]
            for name in ("train", "validation", "test")}
    rows[pair[0]][0]["prompt"] = " shared   prompt "
    rows[pair[1]][0]["prompt"] = "shared prompt"
    rows[pair[1]][0]["completion"] = "different answer"
    splits = {name: Dataset.from_list(value) for name, value in rows.items()}
    def unexpected_load(*args, **kwargs):
        pytest.fail("Model/tokenizer must not load for contaminated splits")
    monkeypatch.setattr(qlora.AutoTokenizer, "from_pretrained", unexpected_load)
    with pytest.raises(ValueError, match="Input overlap"):
        qlora.train_sft("unused", splits["train"], str(tmp_path / "adapter"),
                        eval_dataset=splits["validation"], test_dataset=splits["test"])
    assert not (tmp_path / "adapter").exists()


def test_sft_rejects_ambiguous_and_empty_supplied_splits():
    from finance_model.training.qlora import validate_training_splits

    with pytest.raises(ValueError, match="Ambiguous"):
        validate_training_splits([{"text": "x", "prompt": "p", "completion": "c"}])
    with pytest.raises(ValueError, match="validation dataset is empty"):
        validate_training_splits([{"text": "training"}], [])
    with pytest.raises(ValueError, match="Input overlap"):
        validate_training_splits([{"text": "same  text"}], [{"text": "same text"}])


def test_lora_stops_on_validation_regression_and_restores_best_weights(tmp_path, monkeypatch):
    """Controlled validation scores test selection; these are not model benchmarks."""
    from datasets import Dataset
    from safetensors.torch import load_file
    from transformers import Qwen3Config, Qwen3ForCausalLM

    from finance_model.training import qlora

    monkeypatch.setattr(qlora, "cuda_available", lambda: False)
    base = tmp_path / "base"
    _tokenizer().save_pretrained(base)
    Qwen3ForCausalLM(Qwen3Config(vocab_size=6, hidden_size=16, intermediate_size=32,
                                num_hidden_layers=1, num_attention_heads=2,
                                num_key_value_heads=2, head_dim=8,
                                eos_token_id=1, pad_token_id=1)).save_pretrained(base)
    validation_losses = iter([3.0, 1.0, 2.0, 1.0])  # baseline, epoch 1, epoch 2, restored
    original_evaluate = qlora.Trainer.evaluate
    def controlled_validation(self, *args, **kwargs):
        if kwargs.get("metric_key_prefix") == "test":
            return original_evaluate(self, *args, **kwargs)
        metrics = {"eval_loss": next(validation_losses)}
        self.control = self.callback_handler.on_evaluate(self.args, self.state, self.control, metrics)
        return metrics
    monkeypatch.setattr(qlora.Trainer, "evaluate", controlled_validation)
    output = tmp_path / "adapter"
    result = qlora.train_sft(str(base), Dataset.from_list([{"prompt": "prompt", "completion": "answer"}]),
                             str(output), num_train_epochs=4, early_stopping_patience=1,
                             max_seq_length=16, use_qlora=False, local_files_only=True,
                             eval_dataset=Dataset.from_list([{"prompt": "other", "completion": "answer"}]),
                             test_dataset=Dataset.from_list([{"prompt": "long", "completion": "answer"}]))
    assert result["optimizer_steps"] == 2
    assert result["epochs_completed"] == 2
    assert result["best_validation_loss"] == 1.0
    assert result["best_checkpoint"].endswith("checkpoint-1")
    best = load_file(str(output / "checkpoint-1" / "adapter_model.safetensors"))
    final = load_file(str(output / "adapter_model.safetensors"))
    assert best.keys() == final.keys()
    assert all(torch.equal(best[key], final[key]) for key in best)


def test_ncm_refuses_reference_answer_scoring_and_empty_workload():
    from finance_model.ncm.benchmarking import NCMBenchmarkSuite

    suite = NCMBenchmarkSuite()
    with pytest.raises(ValueError, match="real model_fn"):
        suite.run_finbench_v2()
    for count in (0, -1, True, 1.5):
        with pytest.raises(ValueError):
            suite.run_benchmark(count)


def test_temporal_split_keeps_simultaneous_venues_together():
    from datetime import datetime, timedelta, timezone

    from finance_model.datasets.splitter import chronological_split

    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    times = [start + timedelta(days=i // 3) for i in range(30)]
    split = chronological_split(times, train_fraction=.65, validation_fraction=.20)
    assert max(times[i] for i in split.train) < min(times[i] for i in split.validation)
    assert max(times[i] for i in split.validation) < min(times[i] for i in split.test)
    for kwargs in ({"purge": -1}, {"embargo": -1}, {"purge": 100}):
        with pytest.raises(ValueError):
            chronological_split(times, **kwargs)
    with pytest.raises(ValueError):
        chronological_split([start] * 30)
    with pytest.raises(ValueError):
        chronological_split([t.replace(tzinfo=None) for t in times])


def test_missing_or_invalid_evidence_cannot_pass_model_gates():
    from finance_model.evaluation.model_eval import EvaluationResult, ModelEvaluation
    from quant.forecasting.models import require_baseline_win, walk_forward_mse

    assert not ModelEvaluation("missing", ()).passed
    result = ModelEvaluation("invalid", (EvaluationResult("mse", float("nan"), True, .5),))
    assert not result.passed
    assert result.failed_metrics() == ("mse",)
    for score in (float("nan"), float("inf"), -1):
        with pytest.raises(ValueError):
            require_baseline_win({"ridge": 1, "candidate": score}, candidate="candidate")
    class IncompleteModel:
        def fit(self, X, y):
            return self
        def predict(self, X):
            return np.zeros(len(X) - 1)
    with pytest.raises(ValueError, match="aligned"):
        walk_forward_mse(IncompleteModel, np.arange(20).reshape(-1, 1), np.arange(20),
                         train=10, test=5, step=5)
