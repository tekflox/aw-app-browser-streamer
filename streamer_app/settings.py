"""Config defaults and validation. Pure functions, no I/O."""
from __future__ import annotations

from urllib.parse import urlparse

DEFAULT_INGEST_URL = "rtmps://a.rtmps.youtube.com:443/live2"
DEFAULT_KEY_SECRET = "youtube_stream_key"
RESOLUTIONS = ("1280x720", "1920x1080")
PAGE_GUARDS = ("off", "heartbeat")
API_VERSION = 4  # the container control API this plugin speaks

DEFAULTS: dict = {
    "page_url": "",
    "page_auth_secret": "",
    "ingest_url": DEFAULT_INGEST_URL,
    "stream_key_secret": DEFAULT_KEY_SECRET,
    "reload_interval_s": 0,
    "resolution": "1280x720",
    "fps": 30,
    "bitrate_kbps": 4500,
    "audio_enabled": True,
    "audio_volume": 100,
    "page_guard": "off",
    "stream_autostart": False,
}


class SetupError(Exception):
    """A configuration/environment problem retrying cannot fix. The message
    always carries the fix, and never a secret value."""


def effective(config: dict | None) -> dict:
    cfg = dict(DEFAULTS)
    for k, v in (config or {}).items():
        if k in DEFAULTS and v is not None and v != "":
            cfg[k] = v
    return cfg


def _int(cfg: dict, name: str, lo: int, hi: int) -> None:
    v = cfg[name]
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise SetupError(f"{name} must be a whole number between {lo} and {hi} (Settings, Browser Streamer)")


def validate(config: dict | None) -> dict:
    """Return the effective config or raise SetupError naming the fix."""
    cfg = effective(config)
    page = str(cfg["page_url"])
    if urlparse(page).scheme not in ("http", "https") or not urlparse(page).netloc:
        raise SetupError("page_url is missing or not an http(s) URL: set it in Settings, Browser Streamer")
    if str(cfg["page_auth_secret"]).strip():
        parts = urlparse(page)
        if parts.scheme != "https":
            raise SetupError("page_auth_secret needs an https page_url (Settings, Browser Streamer)")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise SetupError("page_url must not carry a query, fragment or credentials when page_auth_secret is set")
        if cfg["page_guard"] != "heartbeat":
            raise SetupError("page_auth_secret needs page_guard heartbeat, so a failed page load never reaches the stream")
    if urlparse(str(cfg["ingest_url"])).scheme not in ("rtmp", "rtmps"):
        raise SetupError("ingest_url must start with rtmp:// or rtmps:// (Settings, Browser Streamer)")
    if not str(cfg["stream_key_secret"]).strip():
        raise SetupError("stream_key_secret must name an aw-secrets entry (Settings, Browser Streamer)")
    if cfg["resolution"] not in RESOLUTIONS:
        raise SetupError(f"resolution must be one of {', '.join(RESOLUTIONS)} (Settings, Browser Streamer)")
    _int(cfg, "reload_interval_s", 0, 86400)
    _int(cfg, "fps", 5, 60)
    _int(cfg, "bitrate_kbps", 500, 20000)
    if not isinstance(cfg["audio_enabled"], bool):
        raise SetupError("audio_enabled must be true or false (Settings, Browser Streamer)")
    _int(cfg, "audio_volume", 0, 200)
    if cfg["page_guard"] not in PAGE_GUARDS:
        raise SetupError(f"page_guard must be one of {', '.join(PAGE_GUARDS)} (Settings, Browser Streamer)")
    return cfg


def public_view(cfg: dict) -> dict:
    """Effective settings safe to show: everything except the (absent) key."""
    return {k: cfg[k] for k in DEFAULTS}
