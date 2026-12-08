"""``aw-workspace-cli browser-streamer`` — start / stop / status.

Auto-discovered from this app's installed directory (``commands/``). The
command talks to the app's own routes over the workspace HTTP API with the
workspace API key; it holds no state and never sees the stream key.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

COMMAND = "browser-streamer"
DESCRIPTION = "start / stop / status of the YouTube Live browser streamer"

USAGE = """aw-workspace-cli browser-streamer — stream a web page to YouTube Live.

  aw-workspace-cli browser-streamer start [--json]
  aw-workspace-cli browser-streamer stop [--json]
  aw-workspace-cli browser-streamer status [--json]

Settings (page URL, reload interval, ...) live in Settings, Browser Streamer.
Note: 'sending' means ffmpeg is connected and frames advance; the app cannot
see whether YouTube shows the broadcast as live.
"""

PREFIX = "/api/apps/browser-streamer"


def _env_file_value(name: str) -> str | None:
    home = os.environ.get("AW_WORKSPACE_HOME") or os.path.join(
        os.environ.get("AW_WORKSPACE_CONTAINER_DIR", "/opt/aw-workspace"), ".aw-workspace"
    )
    try:
        with open(os.path.join(home, ".env"), encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(f"{name}="):
                    return line.split("=", 1)[1].strip() or None
    except OSError:
        return None
    return None


def _base() -> str:
    return (
        os.environ.get("AW_LOCAL_API_URL")
        or os.environ.get("AW_WORKSPACE_API_URL")
        or _env_file_value("AW_WORKSPACE_API_URL")
        or f"http://127.0.0.1:{os.environ.get('AW_PORT', '9030')}"
    ).rstrip("/")


def _call(method: str, path: str) -> tuple[int, dict]:
    key = os.environ.get("AW_WORKSPACE_API_KEY") or _env_file_value("AW_WORKSPACE_API_KEY")
    headers = {"X-Api-Key": key} if key else {}
    req = urllib.request.Request(_base() + PREFIX + path, method=method, headers=headers,
                                 data=b"" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}


def _format(st: dict) -> str:
    lines = [f"state:      {st.get('state')}", f"desired:    {st.get('desired')}",
             f"autostart:  {'on' if st.get('autostart') else 'off'}"]
    if st.get("attempt"):
        lines.append(f"attempt:    {st['attempt']}")
    if st.get("next_retry_at"):
        lines.append(f"next retry: {st['next_retry_at']}")
    if st.get("last_error"):
        lines.append(f"last error: {st['last_error']}")
    s = st.get("settings") or {}
    lines.append(
        "settings:   "
        + ", ".join(f"{k}={s[k]}" for k in ("page_url", "reload_interval_s", "resolution", "fps", "bitrate_kbps") if k in s)
    )
    return "\n".join(lines)


def run(args: list[str]) -> int:
    args = list(args or [])
    as_json = "--json" in args
    args = [a for a in args if a != "--json"]
    if not args or args[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    verbs = {"start": ("POST", "/start"), "stop": ("POST", "/stop"), "status": ("GET", "/status")}
    if args[0] not in verbs:
        print(f"browser-streamer: unknown command {args[0]!r}\n\n{USAGE}", file=sys.stderr)
        return 2
    try:
        code, body = _call(*verbs[args[0]])
    except (urllib.error.URLError, OSError) as exc:
        print(f"browser-streamer: workspace unreachable ({type(exc).__name__})", file=sys.stderr)
        return 1
    if code != 200:
        print(f"browser-streamer: {body.get('detail', f'HTTP {code}')}", file=sys.stderr)
        return 1
    print(json.dumps(body, indent=2) if as_json else _format(body))
    return 0
