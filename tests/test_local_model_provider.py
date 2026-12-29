"""Canonical/Ollama wire contract and pinned routing constraints."""
import json
from types import SimpleNamespace

import pytest

from ai.gateway import CanonicalGateway, GenerationRequest, ModelUnavailable
from ai.local_provider import ollama_gateway
from ai.registry import ModelRecord, ModelRegistry
from finance_model.ollama_provider import OllamaProvider
from finance_model.inference.provider import GenerationRequest as ProviderRequest


def test_ollama_sends_schema_and_generation_limits(monkeypatch):
    observed = {}
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self):
            return b'{"model":"local","message":{"content":"{}"}}'
    def opening(request, **kwargs):
        observed.update(json.loads(request.data))
        return Response()
    monkeypatch.setattr("finance_model.ollama_provider.urlopen_checked", opening)
    schema = {"type": "object"}
    OllamaProvider(context_size=8192).generate(ProviderRequest(
        "local", [], max_tokens=45, response_schema=schema))
    assert observed["format"] == schema
    assert observed["options"]["num_predict"] == 45
    assert observed["options"]["num_ctx"] == 8192


def test_factory_probes_before_enabling_generation(monkeypatch):
    calls = []
    def generate(self, request):
        calls.append(request)
        return SimpleNamespace(text='{"status":"ok"}', model="local:latest",
                               prompt_tokens=2, completion_tokens=3)
    monkeypatch.setattr(OllamaProvider, "generate", generate)
    gateway = ollama_gateway("local")
    assert len(calls) == 1
    assert gateway.health()["models"][0]["verified"]
    result = gateway.generate(GenerationRequest(response_schema={"required": ["status"]}))
    assert result.structured_output == {"status": "ok"}
    assert len(calls) == 2


@pytest.mark.parametrize("text,model", [('{}', 'local'), ('invalid', 'local'), ('{"status":"ok"}', 'other')])
def test_bad_probe_never_registers_verified_model(monkeypatch, text, model):
    monkeypatch.setattr(OllamaProvider, "generate", lambda *_: SimpleNamespace(
        text=text, model=model, prompt_tokens=0, completion_tokens=0))
    with pytest.raises(ModelUnavailable, match="probe"):
        ollama_gateway("local")


@pytest.mark.parametrize("limits", [{"context_needed": 9000}, {"latency_budget_ms": 1}, {"cost_budget": -1}])
def test_pinned_models_cannot_bypass_budgets(limits):
    registry = ModelRegistry()
    registry.register(ModelRecord("local", verified=True))
    gateway = CanonicalGateway(registry, lambda *_: pytest.fail("provider called"))
    gateway.use_for("quant", "local")
    with pytest.raises(ModelUnavailable, match="budgets"):
        gateway.generate(GenerationRequest(role="quant", **limits))


def test_provider_errors_cannot_be_hidden():
    registry = ModelRegistry()
    registry.register(ModelRecord("local", verified=True))
    gateway = CanonicalGateway(registry, lambda *_: {"errors": ["generation failed"], "text": "ok"})
    with pytest.raises(ModelUnavailable, match="generation errors"):
        gateway.generate(GenerationRequest())
