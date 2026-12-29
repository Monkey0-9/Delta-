"""Connect the canonical gateway to an explicitly configured local Ollama model."""
from __future__ import annotations

import json
import time

from ai.gateway import CanonicalGateway, GenerationRequest, ModelUnavailable
from ai.registry import ModelRecord, ModelRegistry
from finance_model.inference.provider import GenerationRequest as ProviderRequest
from finance_model.ollama_provider import OllamaProvider


def ollama_gateway(model: str, *, base_url: str = "http://127.0.0.1:11434",
                   timeout_s: float = 30.0, context_size: int = 8192) -> CanonicalGateway:
    """Probe structured generation, then register the responding model.

    Verification here covers the transport/schema capability only, never trading
    quality or promotion. No model download, fallback or credential discovery.
    """
    if not model.strip() or not 0 < timeout_s <= 300 or context_size < 4000:
        raise ValueError("model, bounded timeout and context_size >= 4000 required")

    def generate(record: ModelRecord, request: GenerationRequest):
        provider = OllamaProvider(base_url, min(timeout_s, request.timeout_ms / 1000),
                                  context_size=context_size)
        response = provider.generate(ProviderRequest(
            model=record.model_id, messages=[dict(m) for m in request.messages],
            temperature=request.temperature, max_tokens=request.max_tokens,
            response_schema=dict(request.response_schema) or None,
        ))
        # Ollama may append :latest to an unqualified model name.
        if response.model not in (record.model_id, record.model_id + ":latest"):
            raise ModelUnavailable("provider returned a different model")
        structured = json.loads(response.text) if request.response_schema else None
        return {"text": response.text, "structured_output": structured,
                "prompt_tokens": response.prompt_tokens or 0,
                "completion_tokens": response.completion_tokens or 0}

    registry = ModelRegistry()
    record = ModelRecord(model, provider="ollama", max_context=context_size,
                         capabilities=frozenset({"structured_output"}))
    probe = GenerationRequest(
        high_risk=False, max_tokens=32, timeout_ms=int(timeout_s * 1000),
        messages=({"role": "user", "content": 'Return exactly {"status":"ok"}.'},),
        response_schema={"type": "object", "additionalProperties": False,
                         "required": ["status"],
                         "properties": {"status": {"type": "string", "enum": ["ok"]}}},
    )
    started = time.perf_counter()
    try:
        result = generate(record, probe)
        if result["structured_output"] != {"status": "ok"}:
            raise ValueError("probe response did not match schema")
    except Exception as exc:
        raise ModelUnavailable("Configured Ollama model failed structured-output probe") from exc
    latency = (time.perf_counter() - started) * 1000
    registry.register(ModelRecord(
        model, provider="ollama", max_context=context_size,
        capabilities=record.capabilities, latency_ms_p50=latency,
        status="RESEARCH_ONLY",
    ))
    registry.probe(model, lambda _: True)  # Actual successful probe above.
    gateway = CanonicalGateway(registry, generate)
    return gateway
