"""OpenTelemetry for the factory: one span per model call, one parent span per agent run.

Every model call (factory/llm.py) emits a span named "gen_ai.chat" with these attributes:

  gen_ai.system, gen_ai.request.model, gen_ai.usage.input_tokens, gen_ai.usage.output_tokens
  factory.project_id, factory.task_id, factory.stage, factory.agent, factory.tier
  factory.llm.mode        "local" (ollama, on this machine) or "api" (a paid API)
  factory.cost_usd        dollars for the call; absent when the model has no price
  factory.priced          false when the model is missing from config/pricing.yaml

An agent run (factory/agent.py) is a parent span, "factory.agent.run", with no token counts of
its own, so summing the model-call spans never double counts.

Prompt text, replies and keys are never put in a span. Only sizes and names are.

Where the data goes:
  1. data/telemetry/spans.jsonl   one OTLP-style JSON span per line. Always on. Collate it later.
  2. an OTLP collector            when OTEL_EXPORTER_OTLP_ENDPOINT is set and the optional package
                                  opentelemetry-exporter-otlp-proto-http is installed.
  3. the usage ledger             every call with a project is also written to that project's own
                                  SQLite file (table llm_usage), so "which task used which model and
                                  what it cost" is one query. See factory/usage.py.

The provider is owned here, not set as the process-wide one, so the factory never fights an
application that sets its own.
"""

from __future__ import annotations

import contextvars
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
from opentelemetry.trace import Status, StatusCode

from factory import __version__, pricing, store

SERVICE = "syntra-oss"
_lock = threading.Lock()
_provider: TracerProvider | None = None
_provider_key: tuple[str, str] | None = None
_attr: contextvars.ContextVar[dict] = contextvars.ContextVar("factory_attribution", default={})


# --- who a call belongs to ----------------------------------------------------------------

@contextmanager
def attribution(project_id: str | None = None, task_id: str | None = None,
                stage: str | None = None, agent: str | None = None):
    """Tag every model call made inside this block. Inner blocks add to the outer ones.

    Worker threads do not inherit it: set it inside the thread that makes the call.
    """
    merged = dict(_attr.get())
    for key, value in (("project_id", project_id), ("task_id", task_id), ("stage", stage), ("agent", agent)):
        if value is not None:
            merged[key] = value
    token = _attr.set(merged)
    try:
        yield merged
    finally:
        _attr.reset(token)


def current() -> dict:
    return dict(_attr.get())


# --- the provider -------------------------------------------------------------------------

def spans_file() -> Path:
    return store.data_dir() / "telemetry" / "spans.jsonl"


def otlp_endpoint() -> str | None:
    return os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or None


def _build_provider() -> TracerProvider:
    provider = TracerProvider(resource=Resource.create({
        "service.name": SERVICE, "service.version": __version__}))
    path = spans_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a", encoding="utf-8")
    provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter(
        out=handle, formatter=lambda span: span.to_json(indent=None) + os.linesep)))
    endpoint = otlp_endpoint()
    if endpoint:
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.trace.export import BatchSpanProcessor
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        except ImportError:
            pass  # the file export still works; status() says the collector is not wired
    provider._factory_handle = handle  # closed in reset()
    return provider


def tracer():
    """The factory's tracer. Rebuilt when the data folder or collector setting changes."""
    global _provider, _provider_key
    key = (str(spans_file()), otlp_endpoint() or "")
    with _lock:
        if _provider is None or _provider_key != key:
            _close()
            _provider, _provider_key = _build_provider(), key
        return _provider.get_tracer(SERVICE, __version__)


def _close() -> None:
    global _provider
    if _provider is not None:
        _provider.shutdown()
        handle = getattr(_provider, "_factory_handle", None)
        if handle:
            handle.close()
        _provider = None


def reset() -> None:
    """Flush and close the provider. Tests and a clean shutdown use this."""
    global _provider_key
    with _lock:
        _close()
        _provider_key = None


def status() -> dict:
    exporter_ready = True
    if otlp_endpoint():
        try:
            import opentelemetry.exporter.otlp.proto.http.trace_exporter  # noqa: F401
        except ImportError:
            exporter_ready = False
    return {
        "service": SERVICE,
        "spans_file": str(spans_file()),
        "otlp_endpoint": otlp_endpoint(),
        "otlp_exporter_installed": exporter_ready,
    }


# --- spans --------------------------------------------------------------------------------

def mode_of(provider: str) -> str:
    return "local" if provider in pricing.LOCAL_PROVIDERS else "api"


@dataclass
class ModelCall:
    """Filled in by the caller once the model has answered."""

    tokens_in: int = 0
    tokens_out: int = 0


@contextmanager
def model_call(provider: str, model: str | None, tier: str):
    """One span for one model call, plus one row in the project's usage ledger."""
    ctx = current()
    call = ModelCall()
    started = time.perf_counter()
    with tracer().start_as_current_span("gen_ai.chat") as span:
        span.set_attribute("gen_ai.system", provider)
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.request.model", model or "")
        span.set_attribute("factory.tier", tier)
        span.set_attribute("factory.llm.mode", mode_of(provider))
        for key in ("project_id", "task_id", "stage", "agent"):
            if ctx.get(key):
                span.set_attribute(f"factory.{key}", ctx[key])
        try:
            yield call
        except Exception as exc:
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise
        cost = pricing.cost_usd(provider, model, call.tokens_in, call.tokens_out)
        span.set_attribute("gen_ai.usage.input_tokens", call.tokens_in)
        span.set_attribute("gen_ai.usage.output_tokens", call.tokens_out)
        span.set_attribute("factory.priced", cost is not None)
        if cost is not None:
            span.set_attribute("factory.cost_usd", cost)
        if ctx.get("project_id"):
            sc = span.get_span_context()
            store.insert_usage(ctx["project_id"], {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "task_id": ctx.get("task_id"),
                "stage": ctx.get("stage"),
                "agent": ctx.get("agent"),
                "tier": tier,
                "mode": mode_of(provider),
                "provider": provider,
                "model": model or "",
                "tokens_in": call.tokens_in,
                "tokens_out": call.tokens_out,
                "cost_usd": cost,
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "trace_id": f"{sc.trace_id:032x}",
                "span_id": f"{sc.span_id:016x}",
            })


@contextmanager
def agent_span(name: str, tier: str):
    """A parent span for one agent run. It carries no token counts; its children do."""
    ctx = current()
    with tracer().start_as_current_span("factory.agent.run") as span:
        span.set_attribute("factory.agent", name)
        span.set_attribute("factory.tier", tier)
        for key in ("project_id", "task_id", "stage"):
            if ctx.get(key):
                span.set_attribute(f"factory.{key}", ctx[key])
        yield span
