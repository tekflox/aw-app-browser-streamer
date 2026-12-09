"""Control plane: persisted desired state + the reconcile that enforces it.

The container's supervisor owns the real state machine (see
container/supervisor.py). This module only makes the container MATCH the
desired state, and reports a status the CLI/route can show.

Contract (design part 2, section 5):

* desired state is one persisted value, ``running`` or ``stopped``;
* ``start`` validates, sets running, returns immediately (CLI calls have a 30s
  HTTP timeout, so nothing here blocks on the stream actually coming up);
* ``stop`` sets stopped FIRST, then deletes the session, then stops the
  container, so a late reconcile can never resurrect it;
* reconcile ensures the container is up and, when it reports ``idle`` (fresh
  container, or the engine restarted it and the key in its memory is gone),
  reads the key and puts the session again.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from . import settings
from .settings import SetupError

log = logging.getLogger("aw_apps.browser_streamer")

RUNNING = "running"
STOPPED = "stopped"
HTTP_TIMEOUT_S = 8.0

# The session fields the container echoes back in /status (everything but the key).
_SESSION_FIELDS = ("page_url", "ingest_url", "reload_interval_s", "resolution", "fps", "bitrate_kbps",
                   "audio_enabled", "audio_volume", "page_guard")


class ContainerApi:
    """Tiny client for the container's control API."""

    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:  # noqa: S310
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            # Deliberately not the body: the container never echoes values, but
            # nothing here should depend on that.
            raise ConnectionError(f"container API answered HTTP {exc.code} on {method} {path}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ConnectionError(f"container API unreachable ({type(exc).__name__})") from None

    def healthz(self) -> dict:
        return self._call("GET", "/healthz")

    def status(self) -> dict:
        return self._call("GET", "/status")

    def put_session(self, session: dict) -> dict:
        return self._call("PUT", "/session", session)

    def delete_session(self) -> dict:
        return self._call("DELETE", "/session")


class Controller:
    def __init__(
        self,
        *,
        data_dir: str,
        get_config: Callable[[], dict],
        containers: Any,
        fetch_key: Callable[[str], str],
        api_factory: Callable[[str], Any] = ContainerApi,
    ) -> None:
        self.data_dir = data_dir
        self.get_config = get_config
        self.containers = containers
        self.fetch_key = fetch_key
        self.api_factory = api_factory
        self._lock = asyncio.Lock()
        os.makedirs(data_dir, exist_ok=True)

    # ---- setup error (persisted: the leader's reconcile sets it, but the
    # status request may be answered by any worker, each with its own memory)

    @property
    def _setup_path(self) -> str:
        return os.path.join(self.data_dir, "setup_error.json")

    @property
    def setup_error(self) -> str | None:
        try:
            with open(self._setup_path, encoding="utf-8") as fh:
                return json.load(fh).get("error") or None
        except (OSError, ValueError):
            return None

    @setup_error.setter
    def setup_error(self, message: str | None) -> None:
        if message is None:
            try:
                os.unlink(self._setup_path)
            except OSError:
                pass
            return
        tmp = self._setup_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"error": message, "at": time.time()}, fh)
        os.replace(tmp, self._setup_path)

    # ---- desired state (persisted)

    @property
    def _desired_path(self) -> str:
        return os.path.join(self.data_dir, "desired.json")

    def desired(self) -> str:
        try:
            with open(self._desired_path, encoding="utf-8") as fh:
                value = json.load(fh).get("desired")
        except (OSError, ValueError):
            return STOPPED
        return value if value in (RUNNING, STOPPED) else STOPPED

    def set_desired(self, value: str) -> None:
        tmp = self._desired_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"desired": value, "at": time.time()}, fh)
        os.replace(tmp, self._desired_path)

    # ---- container helpers (blocking engine calls run in threads)

    async def _container_status(self) -> dict:
        try:
            return await asyncio.to_thread(self.containers.status)
        except Exception as exc:  # noqa: BLE001
            raise SetupError(
                f"container engine unavailable ({type(exc).__name__}): check the workspace's container engine"
            ) from None

    async def _api(self) -> Any:
        st = await self._container_status()
        return self.api_factory(st["url"]), st

    # ---- activation / controls

    async def activate(self) -> None:
        """Run once on the provisioning worker, after the container is registered.

        autostart on  -> running.
        autostart off -> keep running only if the container reports a live
        session (a core restart must not kill a manually started stream),
        otherwise stopped. Net: fresh install off, autostart on boot when
        enabled, no start on later boots once disabled.
        """
        cfg = settings.effective(self.get_config())
        if cfg["stream_autostart"]:
            self.set_desired(RUNNING)
            return
        if self.desired() == RUNNING and await self._has_live_session():
            return
        self.set_desired(STOPPED)

    async def _has_live_session(self) -> bool:
        try:
            api, st = await self._api()
            if not st.get("running"):
                return False
            snap = await asyncio.to_thread(api.status)
        except (SetupError, ConnectionError):
            return False
        return snap.get("state") in ("starting", "sending", "retrying")

    async def start(self) -> dict:
        settings.validate(self.get_config())  # SetupError -> caller reports the fix
        self.setup_error = None
        self.set_desired(RUNNING)
        return await self.status()

    async def stop(self) -> dict:
        self.set_desired(STOPPED)  # FIRST: a late reconcile must see stopped
        self.setup_error = None
        try:
            api, st = await self._api()
            if st.get("running"):
                try:
                    await asyncio.to_thread(api.delete_session)
                except ConnectionError:
                    pass
        except SetupError:
            pass
        try:
            await asyncio.to_thread(self.containers.stop)
        except Exception as exc:  # noqa: BLE001
            log.warning("browser-streamer: container stop failed: %s", type(exc).__name__)
        return await self.status()

    # ---- reconcile

    async def reconcile(self) -> None:
        """One pass. Idempotent; safe if two workers race (flock + no-op puts)."""
        lock_fd = os.open(os.path.join(self.data_dir, "reconcile.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return
            async with self._lock:
                await self._reconcile_locked()
        finally:
            os.close(lock_fd)

    async def _reconcile_locked(self) -> None:
        want = self.desired()
        try:
            st = await self._container_status()
            if want == STOPPED:
                self.setup_error = None
                if st.get("running"):
                    await asyncio.to_thread(self.containers.stop)
                return
            cfg = settings.validate(self.get_config())
            if not st.get("running"):
                await asyncio.to_thread(self.containers.start)
                st = await self._container_status()
            api = self.api_factory(st["url"])
            try:
                health = await asyncio.to_thread(api.healthz)
            except ConnectionError:
                self.setup_error = None  # still booting; status reports "starting"
                return
            if health.get("api_version") != settings.API_VERSION:
                raise SetupError(
                    f"image/plugin api_version mismatch (image {health.get('api_version')}, "
                    f"plugin {settings.API_VERSION}): reinstall or update the Browser Streamer app"
                )
            snap = await asyncio.to_thread(api.status)
            want_session = {k: cfg[k] for k in _SESSION_FIELDS}
            want_session["page_auth_secret"] = cfg["page_auth_secret"]  # the NAME, so a rename is a change
            if snap.get("session") != want_session:
                body = {k: cfg[k] for k in _SESSION_FIELDS}
                try:
                    body["stream_key"] = await asyncio.to_thread(self.fetch_key, cfg["stream_key_secret"])
                    if cfg["page_auth_secret"]:
                        body["page_auth_secret"] = cfg["page_auth_secret"]
                        body["page_auth_key"] = await asyncio.to_thread(self.fetch_key, cfg["page_auth_secret"])
                except SetupError:
                    # Fail closed: a live session built from the old settings must not keep
                    # broadcasting. Desired stays running, so reconcile recovers by itself.
                    if snap.get("session") is not None:
                        await asyncio.to_thread(api.delete_session)
                    raise
                await asyncio.to_thread(api.put_session, body)
            self.setup_error = None
        except SetupError as exc:
            self.setup_error = str(exc)
            log.warning("browser-streamer setup error: %s", exc)
        except ConnectionError as exc:
            log.warning("browser-streamer: %s", exc)

    # ---- status

    async def status(self) -> dict:
        cfg = settings.effective(self.get_config())
        base = {
            "desired": self.desired(),
            "autostart": bool(cfg["stream_autostart"]),
            "settings": settings.public_view(cfg),
            "state": "stopped",
            "since": None,
            "attempt": 0,
            "next_retry_at": None,
            "last_error": None,
        }
        if base["desired"] == STOPPED:
            return base
        if self.setup_error:
            return {**base, "state": "setup_error", "last_error": self.setup_error}
        try:
            api, st = await self._api()
            if not st.get("running"):
                return {**base, "state": "starting", "last_error": "container is not running yet"}
            snap = await asyncio.to_thread(api.status)
        except SetupError as exc:
            return {**base, "state": "setup_error", "last_error": str(exc)}
        except ConnectionError:
            return {**base, "state": "starting", "last_error": "container is starting"}
        state = snap.get("state", "idle")
        return {
            **base,
            "state": "starting" if state == "idle" else state,
            "since": snap.get("since"),
            "attempt": snap.get("attempt", 0),
            "next_retry_at": snap.get("next_retry_at"),
            "last_error": snap.get("last_error"),
            "reload_count": snap.get("reload_count", 0),
            "last_reload_at": snap.get("last_reload_at"),
            "ffmpeg_processes": snap.get("ffmpeg_processes", 0),
            "audio_source": snap.get("audio_source"),
        }
