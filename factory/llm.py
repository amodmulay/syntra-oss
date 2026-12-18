"""Model routing and model calls, behind one config switch.

Set FACTORY_LLM_PROVIDER to choose the backend:

  ollama      (default) a local Ollama server, at FACTORY_OLLAMA_URL
              (default http://127.0.0.1:11434), model FACTORY_OLLAMA_MODEL
              (default qwen2.5-coder:3b; the 1.5b model gave no valid JSON in 3 of 3 runs)
  anthropic   the Anthropic API, using ANTHROPIC_API_KEY from the environment. Optional.
  none        no model. Callers that need a model fail with ModelUnavailable, and
              deterministic code paths are used instead where they exist.

Keys are read from the environment only. They are never written to a file, never stored,
and never returned by the API. A route reports whether a key is present, not what it is.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

from factory import telemetry

TIERS = ("local", "standard", "premium", "frontier")
PROVIDERS = ("ollama", "anthropic", "none")

ANTHROPIC_MODELS = {
    "local": "claude-haiku-5-5",
    "standard": "claude-sonnet-5-5",
    "premium": "claude-opus-5-5",
    "frontier": "claude-fable-5-2",
}
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "qwen2.5-coder:3b"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"


class ModelUnavailable(Exception):
    """The configured backend cannot answer. Callers report this; they do not guess."""


@dataclass(frozen=True)
class ModelRoute:
    tier: str
    provider: str
    model: str | None
    endpoint: str | None
    ready: bool
    reason: str


@dataclass(frozen=True)
class ChatResult:
    text: str
    tokens_in: int
    tokens_out: int
    model: str


def provider() -> str:
    name = os.environ.get("FACTORY_LLM_PROVIDER", "ollama").strip().lower() or "ollama"
    if name not in PROVIDERS:
        raise ValueError(f"FACTORY_LLM_PROVIDER must be one of {', '.join(PROVIDERS)}, not '{name}'")
    return name


def ollama_reachable(url: str, timeout: float = 0.5) -> bool:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/api/tags", timeout=timeout):
            return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def get_model(tier: str) -> ModelRoute:
    if tier not in TIERS:
        raise ValueError(f"tier must be one of {', '.join(TIERS)}")
    name = provider()

    if name == "none":
        return ModelRoute(tier, "none", None, None, False, "no model configured; rules decide")

    if name == "ollama":
        url = os.environ.get("FACTORY_OLLAMA_URL", DEFAULT_OLLAMA_URL)
        model = os.environ.get("FACTORY_OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL)
        if ollama_reachable(url):
            return ModelRoute(tier, "ollama", model, url, True, "ollama is running")
        return ModelRoute(tier, "ollama", model, url, False, f"no ollama server at {url}")

    # anthropic: the key is checked for presence only, and never returned
    model = ANTHROPIC_MODELS[tier]
    if os.environ.get("ANTHROPIC_API_KEY"):
        return ModelRoute(tier, "anthropic", model, ANTHROPIC_URL, True, "key is set")
    return ModelRoute(tier, "anthropic", model, ANTHROPIC_URL, False, "ANTHROPIC_API_KEY is not set")


def set_provider(name: str) -> str:
    """Switch the backend for this server process only. Nothing is written to a file."""
    name = name.strip().lower()
    if name not in PROVIDERS:
        raise ValueError(f"provider must be one of {', '.join(PROVIDERS)}, not '{name}'")
    os.environ["FACTORY_LLM_PROVIDER"] = name
    return name


def _route_view(tier: str) -> dict:
    route = asdict(get_model(tier))
    # "local" runs on this machine and costs nothing; "api" is a paid API; "off" has no model.
    route["mode"] = "off" if route["provider"] == "none" else telemetry.mode_of(route["provider"])
    return route


def routes() -> dict:
    """Every tier's route, safe to show. Contains no key values."""
    name = provider()
    return {
        "provider": name,
        "mode": "off" if name == "none" else telemetry.mode_of(name),
        "tiers": {t: _route_view(t) for t in TIERS},
    }


def chat(tier: str, messages: list[dict], timeout: float = 180.0, schema: dict | None = None) -> ChatResult:
    """One model call. Raises ModelUnavailable if the route is not ready, and never falls back.

    `schema` (a JSON schema) makes Ollama constrain the reply to that shape while it decodes.
    Small models produce unparseable JSON without it; with it the reply always parses.
    """
    route = get_model(tier)
    if not route.ready:
        raise ModelUnavailable(route.reason)
    with telemetry.model_call(route.provider, route.model, tier) as call:
        if route.provider == "ollama":
            result = _ollama_chat(route, messages, timeout, schema)
        else:
            result = _anthropic_chat(route, messages, timeout)
        call.tokens_in, call.tokens_out = result.tokens_in, result.tokens_out
    return result


def _post_json(url: str, body: dict, headers: dict, timeout: float) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        raise ModelUnavailable(f"model call failed: {exc}") from exc


def _ollama_chat(route: ModelRoute, messages: list[dict], timeout: float, schema: dict | None = None) -> ChatResult:
    data = _post_json(
        f"{route.endpoint.rstrip('/')}/api/chat",
        {
            "model": route.model,
            "messages": messages,
            "stream": False,
            "format": schema if schema is not None else "json",
            "options": {
                "temperature": 0,
                # Stop at the chat template's end markers, and cap one reply. A small
                # model can otherwise run on with control tokens until the budget ends.
                "stop": ["<|im_end|>", "<|im_start|>", "<|endoftext|>"],
                "num_predict": 2048,
            },
        },
        {},
        timeout,
    )
    return ChatResult(
        text=data.get("message", {}).get("content", ""),
        tokens_in=int(data.get("prompt_eval_count", 0)),
        tokens_out=int(data.get("eval_count", 0)),
        model=route.model,
    )


def _anthropic_chat(route: ModelRoute, messages: list[dict], timeout: float) -> ChatResult:
    system = "\n".join(m["content"] for m in messages if m["role"] == "system")
    turns = [m for m in messages if m["role"] != "system"]
    data = _post_json(
        route.endpoint,
        {"model": route.model, "max_tokens": 4096, "system": system, "messages": turns},
        {
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
        },
        timeout,
    )
    text = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
    usage = data.get("usage", {})
    return ChatResult(
        text=text,
        tokens_in=int(usage.get("input_tokens", 0)),
        tokens_out=int(usage.get("output_tokens", 0)),
        model=route.model,
    )
