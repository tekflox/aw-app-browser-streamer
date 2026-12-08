"""Reading the stream key from aw-secrets over the workspace's own HTTP API.

The key goes aw-secrets -> this process's memory -> the put-session body. Never
a file, never an env var, never a log line.

A gated read sends a human a Telegram prompt, and the reconcile tick would send
one per tick. So we LIST first (free, ungated) and only call read when the
secret exists and its gate is off.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from .settings import SetupError

PREFIX = "/api/apps/secrets"
TIMEOUT_S = 10.0


def _base() -> str:
    return (
        os.environ.get("AW_LOCAL_API_URL")
        or os.environ.get("AW_WORKSPACE_API_URL")
        or f"http://127.0.0.1:{os.environ.get('AW_PORT', '9030')}"
    ).rstrip("/")


def _call(method: str, path: str, body: dict | None = None):
    headers = {"Content-Type": "application/json"}
    key = os.environ.get("AW_WORKSPACE_API_KEY")
    if key:
        headers["X-Api-Key"] = key
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(_base() + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SetupError(
            "the aw-secrets store is unreachable "
            f"({type(exc).__name__}): check that the Secrets app is installed and running"
        ) from exc


def fetch_stream_key(name: str) -> str:
    """The key's value, or SetupError naming the fix. Never prompts a human."""
    status, listing = _call("GET", f"{PREFIX}/secrets")
    if status != 200:
        raise SetupError(
            f"the aw-secrets store answered HTTP {status}: check that the Secrets app is installed and running"
        )
    entry = next((s for s in listing.get("secrets", []) if s.get("name") == name), None)
    if entry is None:
        raise SetupError(
            f"secret '{name}' does not exist: add it in Apps, Secrets (or change stream_key_secret in Settings)"
        )
    if not entry.get("auto_approve"):
        raise SetupError(
            f"secret '{name}' is approval-gated, so unattended start is impossible: "
            "turn the gate off for it in Apps, Secrets"
        )
    status, result = _call("POST", f"{PREFIX}/secrets/{name}/read", {"reason": "Browser Streamer: start the stream"})
    value = result.get("value") if status == 200 else None
    if not isinstance(value, str) or not value:
        raise SetupError(f"could not read secret '{name}' (HTTP {status}): check its gate in Apps, Secrets")
    return value
