"""Source adapters for stage 1: GitHub Issues and Slack messages.

An adapter does two jobs and nothing else:
  1. Check that the request really came from the source (an HMAC signature).
  2. Turn the source's payload into the factory's task fields (source, title, body).

Secrets come from environment variables, never from project files. Each project
has its own secret, named WEBHOOK_SECRET_<PROJECT_ID>, so one project's secret can
never verify another project's webhook. If the secret is missing, the webhook is
refused (fail closed).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time

MAX_TITLE_CHARS = 200
REPLAY_WINDOW_SECONDS = 300


class AdapterError(Exception):
    """A payload we cannot turn into a task. The API answers with 400."""


def secret_for(project_id: str) -> str | None:
    name = "WEBHOOK_SECRET_" + project_id.upper().replace("-", "_")
    return os.environ.get(name) or None


def verify_github(secret: str, body: bytes, signature_header: str | None) -> bool:
    """GitHub sends 'X-Hub-Signature-256: sha256=<hex>' over the raw body."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def verify_slack(
    secret: str, body: bytes, timestamp: str | None, signature: str | None, now: float | None = None
) -> bool:
    """Slack signs 'v0:<timestamp>:<raw body>' and rejects old timestamps (replay)."""
    if not timestamp or not signature or not timestamp.isdigit():
        return False
    current = time.time() if now is None else now
    if abs(current - int(timestamp)) > REPLAY_WINDOW_SECONDS:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def github_issue_to_task(event: str, payload: dict) -> dict | None:
    """Return task fields for an issue event, or None when the event is not for us."""
    if event != "issues" or payload.get("action") not in {"opened", "edited", "reopened"}:
        return None
    issue = payload.get("issue")
    if not isinstance(issue, dict) or not issue.get("title"):
        raise AdapterError("github issue payload has no title")
    return {
        "source": "github",
        "title": str(issue["title"])[:MAX_TITLE_CHARS],
        "body": str(issue.get("body") or ""),
    }


def slack_event_to_task(payload: dict) -> dict | None:
    """Return task fields for a Slack message event, or None for anything else.

    Bot messages and edits are skipped so the factory never reacts to itself.
    """
    event = payload.get("event")
    if not isinstance(event, dict) or event.get("type") != "message":
        return None
    if event.get("subtype") or event.get("bot_id"):
        return None
    text = str(event.get("text") or "").strip()
    if not text:
        return None
    first_line = text.splitlines()[0]
    return {
        "source": "slack",
        "title": first_line[:MAX_TITLE_CHARS],
        "body": text,
    }
