"""GitHub tokens are read from the environment only and are never returned, logged or stored."""

from __future__ import annotations

import os
import re


def _env_suffix(project_id: str) -> str:
    """The project id in upper case, with every character that is not a letter or digit turned into '_'."""
    return re.sub(r"[^A-Za-z0-9]", "_", project_id.upper())


def token_for(project_id: str) -> str | None:
    """The project's read token, else the shared one. Read from the environment every time."""
    own = os.environ.get("GITHUB_TOKEN_" + _env_suffix(project_id))
    return own or os.environ.get("GITHUB_TOKEN") or None


def write_token_for(project_id: str) -> str | None:
    """The project's write token. Only GITHUB_WRITE_TOKEN_<PROJECT> counts; a shared GITHUB_WRITE_TOKEN is ignored."""
    return os.environ.get("GITHUB_WRITE_TOKEN_" + _env_suffix(project_id)) or None
