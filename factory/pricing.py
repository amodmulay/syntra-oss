"""What a model call cost, from token counts and a price table in config/pricing.yaml.

Prices are data, not code: set FACTORY_PRICING_FILE to use another file. A model with no
entry is "unpriced" and its cost is None, so a missing price never looks like a free call.
Local models (provider "ollama") cost nothing to call, so they are priced at 0.0.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml

from factory.config import REPO_ROOT

LOCAL_PROVIDERS = ("ollama",)


def pricing_file() -> Path:
    return Path(os.environ.get("FACTORY_PRICING_FILE") or REPO_ROOT / "config" / "pricing.yaml")


@lru_cache(maxsize=8)
def _load(path: str, mtime: float) -> dict:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    models = data.get("models") or {}
    return models if isinstance(models, dict) else {}


def table() -> dict:
    path = pricing_file()
    if not path.is_file():
        return {}
    return _load(str(path), path.stat().st_mtime)


def cost_usd(provider: str, model: str | None, tokens_in: int, tokens_out: int) -> float | None:
    """Dollars for one call, or None when the model has no price."""
    if provider in LOCAL_PROVIDERS:
        return 0.0
    entry = table().get(model or "")
    if not isinstance(entry, dict):
        return None
    try:
        rate_in, rate_out = float(entry["input_per_mtok"]), float(entry["output_per_mtok"])
        threshold = entry.get("long_prompt_tokens")
        if threshold and tokens_in > int(threshold):
            rate_in = float(entry.get("long_input_per_mtok", rate_in))
            rate_out = float(entry.get("long_output_per_mtok", rate_out))
    except (KeyError, TypeError, ValueError):
        return None
    return round((tokens_in * rate_in + tokens_out * rate_out) / 1_000_000, 8)
