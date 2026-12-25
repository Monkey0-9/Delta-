"""Remote weights must have an immutable revision before any download."""
import pytest

from finance_model.model_source import model_revision


@pytest.mark.parametrize("revision", [None, "main", "v1", "abc1234", "x" * 40])
def test_unpinned_remote_models_refused(monkeypatch, revision):
    monkeypatch.delenv("DELTA_MODEL_REVISION", raising=False)
    with pytest.raises(ValueError):
        model_revision("fixture/model", revision)


def test_full_revision_applies_to_remote_and_env(monkeypatch):
    commit = "0123456789abcdef" * 2 + "01234567"
    assert model_revision("fixture/model", commit) == commit
    monkeypatch.setenv("DELTA_MODEL_REVISION", commit)
    assert model_revision("fixture/model") == commit


def test_existing_local_and_offline_sources_need_no_download_pin(tmp_path, monkeypatch):
    monkeypatch.delenv("DELTA_MODEL_REVISION", raising=False)
    assert model_revision(str(tmp_path)) is None
    assert model_revision("fixture/model", local_files_only=True) is None


def test_qlora_refuses_unpinned_model_before_loader(monkeypatch):
    from finance_model.training import qlora
    monkeypatch.delenv("DELTA_MODEL_REVISION", raising=False)
    monkeypatch.setattr(qlora.AutoModelForCausalLM, "from_pretrained",
                        lambda *a, **kw: pytest.fail("unverified model reached loader"))
    with pytest.raises(ValueError, match="pinned revision"):
        qlora._load_model(qlora.TrainingConfig("fixture/model", "unused", use_qlora=False))
