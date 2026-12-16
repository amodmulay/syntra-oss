"""Model routing behind one config switch. This was the stage 0 gap `get_model()`.

Set FACTORY_LLM_PROVIDER to choose the backend:

  none        (default) no model. The deterministic rules do the work.
  ollama      a local Ollama server, at FACTORY_OLLAMA_URL (default http://127.0.0.1:11434)
  anthropic   the Anthropic API, using ANTHROPIC_API_KEY from the environment

Keys are read from the environment only. They are never written to a file, never
stored, and never returned by the API. A route reports whether a key is present, not
what it is.

Nothing calls a model yet. This stage only decides which model a tier would use and
whether that backend is ready.
"""

from __future__ import annotations

import os
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

TIERS = ("local", "standard", "premium", "frontier")
PROVIDERS = ("none", "ollama", "anthropic")

ANTHROPIC_MODELS = {
    "local": "claude-haiku-5-5",
    "standard": "claude-sonnet-5-5",
    "premium": "claude-opus-5-5",
    "frontier": "claude-fable-5-2",
}
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "llama3.2"


@dataclass(frozen=True)
class ModelRoute:
    tier: str
    provider: str
    model: str | None
    endpoint: str | None
    ready: bool
    reason: str


def provider() -> str:
    name = os.environ.get("FACTORY_LLM_PROVIDER", "none").strip().lower() or "none"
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
        return ModelRoute(tier, "anthropic", model, "https://api.anthropic.com", True, "key is set")
    return ModelRoute(tier, "anthropic", model, "https://api.anthropic.com", False, "ANTHROPIC_API_KEY is not set")


def routes() -> dict:
    """Every tier's route, safe to show. Contains no key values."""
    return {"provider": provider(), "tiers": {t: asdict(get_model(t)) for t in TIERS}}
