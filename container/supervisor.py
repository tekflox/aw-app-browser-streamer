#!/usr/bin/env python3
"""Browser Streamer supervisor: the only process in the container.

Owns the whole runtime state machine for ONE stream session:

    idle -> starting -> sending -> retrying -> starting -> ...

and the pipeline it keeps alive: Xvfb + kiosk Chromium + one ffmpeg that grabs
the X display and pushes FLV to the ingest URL. A control API on STREAMER_PORT
is the only way in:

    GET    /healthz   liveness + api_version
    GET    /status    state machine snapshot (never contains the key)
    PUT    /session   desired session (carries the stream key; write-only)
    DELETE /session   stop streaming, go idle

Secrecy rules (design: "Risks for the coders"):
  * the key lives only in memory here and in ffmpeg's argv;
  * argv is never logged, request bodies are never echoed in an error;
  * every line of ffmpeg output and every stored error goes through redact().

Stdlib only: the image ships python3 and nothing else.
"""
from __future__ import annotations

import base64
import http.client
import json
import math
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_VERSION = 5  # v5: relay keeps the page query, injects the live-page heartbeat, drops frame-ancestors + SSE

DISPLAY = os.environ.get("DISPLAY", ":99")
PORT = int(os.environ.get("STREAMER_PORT", "8080"))
CDP_PORT = 9222
# Guarded shell (page_guard=heartbeat): a loopback-only listener, a different
# port from the control API, serving the page Chromium actually opens.
SHELL_PORT = int(os.environ.get("STREAMER_SHELL_PORT", "8081"))
SHELL_URL = f"http://127.0.0.1:{SHELL_PORT}/"
# Auth relay (session carries page_auth_key): a third loopback-only listener.
# Chromium and the shell only ever see this URL; the key stays in this process.
RELAY_PORT = int(os.environ.get("STREAMER_RELAY_PORT", "8082"))
RELAY_URL = f"http://127.0.0.1:{RELAY_PORT}/"
RELAY_TIMEOUT_S = 15.0
RELAY_MAX_BYTES = 8 * 1024 * 1024
RELAY_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
# Upstream response headers worth passing on. Everything else (Set-Cookie,
# Location, hop-by-hop, Content-Encoding) is dropped on purpose.
RELAY_PASS_HEADERS = (
    "content-type", "cache-control", "content-security-policy", "referrer-policy", "x-content-type-options",
)
PAGE_GUARDS = ("off", "heartbeat")
HOST_PLACEHOLDER = "{workspace_host}"
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+(:[0-9]{1,5})?$")
PROFILE_DIR = "/tmp/streamer-profile"
# Audio: a PulseAudio daemon with one null sink, reachable only through a unix
# socket in a private dir (no TCP module is ever loaded, so no port opens).
PULSE_DIR = "/tmp/streamer-pulse"
PULSE_SOCKET = PULSE_DIR + "/native"
PULSE_SINK = "streamer"
# Chromium's paint -> x11grab path lags its audio by ~0.2 s (measured with a
# flash+beep page), so the audio is delayed by the same constant to line up.
AUDIO_DELAY_MS = int(os.environ.get("STREAMER_AUDIO_DELAY_MS", "215"))
# Raw 1080p BGRA frames are ~8 MiB each: 32 queued = ~256 MiB, bounded well inside the 4 GiB container limit.
GRAB_QUEUE = "32"

BACKOFF_MIN_S = float(os.environ.get("STREAMER_BACKOFF_MIN_S", "2"))
BACKOFF_MAX_S = float(os.environ.get("STREAMER_BACKOFF_MAX_S", "60"))
HEALTHY_RESET_S = float(os.environ.get("STREAMER_HEALTHY_RESET_S", "120"))
# ffmpeg progress must advance within this window, or the pipeline is wedged.
STALL_S = float(os.environ.get("STREAMER_STALL_S", "20"))
STARTUP_GRACE_S = float(os.environ.get("STREAMER_STARTUP_GRACE_S", "30"))

RESOLUTIONS = {"1280x720": (1280, 720), "1920x1080": (1920, 1080)}

SESSION_FIELDS = (
    "page_url",
    "ingest_url",
    "stream_key",
    "reload_interval_s",
    "resolution",
    "fps",
    "bitrate_kbps",
    "audio_enabled",
    "audio_volume",
    "page_guard",
)
# Optional, write-only like stream_key: never echoed, never logged.
OPTIONAL_SECRET_FIELDS = ("page_auth_key",)
# Optional, not secret: the NAME of the Secrets entry the key came from (echoed in /status).


# --------------------------------------------------------------------------
# redaction
# --------------------------------------------------------------------------

_secret_lock = threading.Lock()
_secrets: set[str] = set()


def set_secrets(*values: str) -> None:
    with _secret_lock:
        _secrets.clear()
        for v in values:
            if v:
                _secrets.add(v)
                _secrets.add(urllib.parse.quote(v, safe=""))


def redact(text: str) -> str:
    """Exact-string redaction of everything registered as secret."""
    with _secret_lock:
        values = sorted(_secrets, key=len, reverse=True)
    for v in values:
        text = text.replace(v, "***")
    return text


def log(msg: str) -> None:
    print(redact(msg), flush=True)


# --------------------------------------------------------------------------
# session validation
# --------------------------------------------------------------------------


class SessionError(ValueError):
    """Invalid session body. Messages name the FIELD only, never its value."""


def parse_session(body: dict) -> dict:
    if not isinstance(body, dict):
        raise SessionError("body must be a JSON object")
    out: dict = {}
    for name in SESSION_FIELDS:
        if name not in body:
            raise SessionError(f"missing field {name}")
        out[name] = body[name]
    for name in ("page_url", "ingest_url", "stream_key"):
        if not isinstance(out[name], str) or not out[name]:
            raise SessionError(f"field {name} must be a non-empty string")
    if urllib.parse.urlparse(out["page_url"]).scheme not in ("http", "https"):
        raise SessionError("field page_url must be http(s)")
    if urllib.parse.urlparse(out["ingest_url"]).scheme not in ("rtmp", "rtmps"):
        raise SessionError("field ingest_url must be rtmp(s)")
    for name, lo, hi in (
        ("reload_interval_s", 0, 86400),
        ("fps", 5, 60),
        ("bitrate_kbps", 500, 20000),
    ):
        v = out[name]
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            raise SessionError(f"field {name} must be an integer in {lo}..{hi}")
    if not isinstance(out["audio_enabled"], bool):
        raise SessionError("field audio_enabled must be a boolean")
    v = out["audio_volume"]
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 200:
        raise SessionError("field audio_volume must be an integer in 0..200")
    if out["resolution"] not in RESOLUTIONS:
        raise SessionError("field resolution is not supported")
    if out["page_guard"] not in PAGE_GUARDS:
        raise SessionError("field page_guard is not supported")
    expanded = expand_page_url(out["page_url"])
    if expanded is None:
        raise SessionError("page_url uses {workspace_host} but AW_WORKSPACE_HOST is not set")
    key = body.get("page_auth_key")
    if key is not None and (not isinstance(key, str) or not key):
        raise SessionError("field page_auth_key must be a non-empty string")
    if key:
        parts = urllib.parse.urlparse(expanded)
        if parts.scheme != "https":
            raise SessionError("field page_auth_key requires an https page_url")
        if out["page_guard"] != "heartbeat":
            raise SessionError("field page_auth_key requires page_guard heartbeat")
        if parts.fragment or parts.username or parts.password:
            raise SessionError("page_url must not carry a fragment or credentials with page_auth_key")
    out["page_auth_key"] = key or None
    name = body.get("page_auth_secret")
    if name is not None and not isinstance(name, str):
        raise SessionError("field page_auth_secret must be a string")
    out["page_auth_secret"] = (name or "") if key else ""
    return out


def expand_page_url(url: str) -> str | None:
    """page_url with ``{workspace_host}`` replaced from AW_WORKSPACE_HOST.

    None when the placeholder is present but the env var is unset or not a
    plain host name: the caller keeps the cover down instead of crashing."""
    if HOST_PLACEHOLDER not in url:
        return url
    host = os.environ.get("AW_WORKSPACE_HOST", "").strip()
    if not _HOST_RE.match(host):
        return None
    return url.replace(HOST_PLACEHOLDER, host)


COVER_TEXT = "The broadcast will resume shortly"

_SHELL_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Broadcast</title>
<style>
html,body{margin:0;height:100%;background:#0b0d12;overflow:hidden}
iframe{position:fixed;inset:0;width:100%;height:100%;border:0}
#cover{position:fixed;inset:0;z-index:2;background:#0b0d12;color:#cfd6e4;display:flex;
align-items:center;justify-content:center;font:600 32px system-ui,sans-serif}
#cover.off{display:none}
</style></head><body>
<div id="cover">__COVER__</div>
<script>
var SRC=__SRC__,ORIGIN=__ORIGIN__,f=null,last=0,built=0,cover=document.getElementById("cover");
function build(){
  if(f){f.remove();f=null}
  if(!SRC)return;
  f=document.createElement("iframe");
  f.referrerPolicy="no-referrer";
  f.setAttribute("sandbox","allow-scripts allow-same-origin");
  f.setAttribute("allow","autoplay");
  f.addEventListener("load",function(){last=0;cover.className=""});
  f.src=SRC;
  document.body.insertBefore(f,cover);
  built=Date.now();
}
addEventListener("message",function(e){
  if(f&&e.source===f.contentWindow&&e.origin===ORIGIN&&e.data&&e.data.aw==="heartbeat")last=Date.now();
});
setInterval(function(){
  var ok=Date.now()-last<10000;
  cover.className=ok?"off":"";
  if(!ok&&Date.now()-built>15000)build();
},500);
build();
</script></body></html>
"""


def _js_str(value: str | None) -> str:
    # JSON string, safe inside an inline <script>.
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def canonical_origin(u: urllib.parse.ParseResult) -> str:
    """Origin as a browser serializes it: lowercase, default port dropped."""
    scheme = (u.scheme or "").lower()
    host = (u.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = u.port
    if port is None or port == {"http": 80, "https": 443}.get(scheme):
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def shell_page(session: dict | None) -> tuple[str, str | None]:
    """(html, framed origin or None) for the current session."""
    src = None
    origin = None
    if session and session.get("page_guard") == "heartbeat":
        if session.get("page_auth_key"):
            q = urllib.parse.urlparse(expand_page_url(session["page_url"]) or "").query
            src = RELAY_URL + (f"?{q}" if q else "")  # the page reads its own location.search
        else:
            src = expand_page_url(session["page_url"])
    if src:
        u = urllib.parse.urlparse(src)
        origin = canonical_origin(u)
    html = (
        _SHELL_HTML.replace("__COVER__", COVER_TEXT)
        .replace("__SRC__", _js_str(src))
        .replace("__ORIGIN__", _js_str(origin))
    )
    return html, origin


# --------------------------------------------------------------------------
# minimal websocket client (CDP) — stdlib has none
# --------------------------------------------------------------------------


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("websocket closed")
        buf += chunk
    return buf


def _ws_read_frame(sock: socket.socket) -> tuple[int, bytes]:
    b1, b2 = _recv_exact(sock, 2)
    opcode = b1 & 0x0F
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack(">H", _recv_exact(sock, 2))
    elif length == 127:
        (length,) = struct.unpack(">Q", _recv_exact(sock, 8))
    mask = _recv_exact(sock, 4) if b2 & 0x80 else b""
    payload = _recv_exact(sock, length) if length else b""
    if mask:
        payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
    return opcode, payload


def cdp_call(ws_path: str, method: str, params: dict | None = None, timeout: float = 5.0):
    """One CDP request over a throwaway websocket; returns the `result` dict."""
    sock = socket.create_connection(("127.0.0.1", CDP_PORT), timeout=timeout)
    try:
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(
            (
                f"GET {ws_path} HTTP/1.1\r\nHost: 127.0.0.1:{CDP_PORT}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(1024)
            if not chunk:
                raise ConnectionError("cdp handshake closed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("cdp handshake refused")
        payload = json.dumps({"id": 1, "method": method, "params": params or {}}).encode()
        mask = os.urandom(4)
        masked = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
        n = len(payload)
        if n < 126:
            header = struct.pack(">BB", 0x81, 0x80 | n)
        elif n < 65536:
            header = struct.pack(">BBH", 0x81, 0x80 | 126, n)
        else:
            header = struct.pack(">BBQ", 0x81, 0x80 | 127, n)
        sock.sendall(header + mask + masked)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            opcode, data = _ws_read_frame(sock)
            if opcode != 1:
                continue
            msg = json.loads(data)
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError("cdp error")
                return msg.get("result", {})
        raise TimeoutError("cdp call timed out")
    finally:
        sock.close()


def cdp_page_ws() -> str:
    """WebSocket path of the first page target (raises if there is none)."""
    with urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=3) as r:
        targets = json.load(r)
    for t in targets:
        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
            return urllib.parse.urlparse(t["webSocketDebuggerUrl"]).path
    raise RuntimeError("no page target")


def pulse_env() -> dict:
    return dict(os.environ, PULSE_SERVER="unix:" + PULSE_SOCKET, XDG_RUNTIME_DIR=PULSE_DIR)


def effective_sink_state(session: dict) -> tuple[int, bool]:
    """(volume percent, muted) the sink should have for this session.
    Muting the null sink silences its .monitor, which is what ffmpeg records."""
    vol = int(session["audio_volume"])
    return vol, (not session["audio_enabled"]) or vol == 0


def pactl(*args: str, timeout: float = 5.0) -> bool:
    try:
        r = subprocess.run(
            ["pactl", *args], env=pulse_env(), capture_output=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def apply_sink_state(session: dict) -> bool:
    """Set the sink volume/mute with pactl (live, no ffmpeg restart)."""
    vol, muted = effective_sink_state(session)
    # Percent of LINEAR amplitude (100 = unchanged, 50 = -6 dB, 200 = +6 dB).
    # pactl's own "%" is a cubic scale, so the level is passed in dB instead.
    level = f"{20 * math.log10(vol / 100):.2f}dB" if vol > 0 else "-60dB"
    ok = pactl("set-sink-volume", PULSE_SINK, level)
    ok = pactl("set-sink-mute", PULSE_SINK, "1" if muted else "0") and ok
    return ok


# --------------------------------------------------------------------------
# the pipeline: Xvfb + pulseaudio + chromium + ffmpeg
# --------------------------------------------------------------------------


def _kill_group(proc: subprocess.Popen | None, grace_s: float = 3.0) -> None:
    """Kill a child's whole process group and WAIT for the reap."""
    if proc is None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        pgid = None
    if pgid is not None:
        for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 5.0)):
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                break
            try:
                proc.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


class Pipeline:
    """One generation of Xvfb + Chromium + ffmpeg for a given session."""

    def __init__(self, session: dict, on_line) -> None:
        self.session = session
        self._on_line = on_line
        self.xvfb: subprocess.Popen | None = None
        self.pulse: subprocess.Popen | None = None
        self.audio_source = "silent"  # "pulse" | "silent" (fallback)
        self.chromium: subprocess.Popen | None = None
        self.ffmpeg: subprocess.Popen | None = None
        self.started_at = time.monotonic()
        self.out_time_us = 0
        self.last_progress_at = 0.0
        self.progress_seen = False
        self._threads: list[threading.Thread] = []

    # ---- start

    def start(self) -> None:
        s = self.session
        w, h = RESOLUTIONS[s["resolution"]]
        for stale in ("/tmp/.X99-lock", "/tmp/.X11-unix/X99"):
            try:
                os.unlink(stale)
            except OSError:
                pass
        os.makedirs("/tmp/.X11-unix", exist_ok=True)
        shutil.rmtree(PROFILE_DIR, ignore_errors=True)

        self.xvfb = subprocess.Popen(
            ["Xvfb", DISPLAY, "-screen", "0", f"{w}x{h}x24", "-ac", "-noreset"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._wait(self.x_ready, 10, "Xvfb did not start")

        env = dict(os.environ, DISPLAY=DISPLAY)
        self.start_audio()
        if self.audio_source == "pulse":
            env.update(pulse_env())
        self.chromium = subprocess.Popen(
            self.chromium_argv(s, w, h),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._wait(self.cdp_alive, 30, "Chromium did not come up")

        self.ffmpeg = subprocess.Popen(
            self.ffmpeg_argv(s, w, h, audio=self.audio_source == "pulse"),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
        self.last_progress_at = time.monotonic()
        for target, stream in ((self._read_progress, self.ffmpeg.stdout), (self._read_err, self.ffmpeg.stderr)):
            t = threading.Thread(target=target, args=(stream,), daemon=True)
            t.start()
            self._threads.append(t)

    def start_audio(self) -> None:
        """Bring up PulseAudio + the null sink. Any failure falls back to the
        silent track so the ingest is never starved (audio_source says which)."""
        shutil.rmtree(PULSE_DIR, ignore_errors=True)
        try:
            os.makedirs(PULSE_DIR, mode=0o700, exist_ok=True)
            self.pulse = subprocess.Popen(
                [
                    "pulseaudio", "-n", "--daemonize=no", "--exit-idle-time=-1",
                    "--disable-shm=yes", "--log-target=stderr", "--log-level=error",
                    f"--load=module-native-protocol-unix socket={PULSE_SOCKET} auth-anonymous=1",
                    f"--load=module-null-sink sink_name={PULSE_SINK} "
                    "sink_properties=device.description=BrowserStreamer",
                ],
                env=pulse_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._wait(lambda: pactl("info"), 8, "PulseAudio did not start")
            if not (pactl("set-default-sink", PULSE_SINK) and apply_sink_state(self.session)):
                raise RuntimeError("PulseAudio sink setup failed")
            self.audio_source = "pulse"
        except Exception as exc:  # noqa: BLE001
            log(f"audio unavailable, streaming a silent track ({type(exc).__name__})")
            _kill_group(self.pulse)
            self.pulse = None
            self.audio_source = "silent"

    def set_audio(self, session: dict) -> bool:
        """Apply volume/mute live. False when it cannot be done in place."""
        return self.audio_source == "pulse" and apply_sink_state(session)

    @staticmethod
    def chromium_argv(s: dict, w: int, h: int) -> list[str]:
        return [
            "chromium",
            "--kiosk",
            f"--remote-debugging-port={CDP_PORT}",
            "--remote-debugging-address=127.0.0.1",
            "--remote-allow-origins=*",
            f"--user-data-dir={PROFILE_DIR}",
            f"--window-size={w},{h}",
            "--window-position=0,0",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-infobars",
            "--disable-session-crashed-bubble",
            "--noerrdialogs",
            "--hide-scrollbars",
            "--autoplay-policy=no-user-gesture-required",
            "--force-device-scale-factor=1",
            "--force-color-profile=srgb",
            "--use-gl=angle",
            "--use-angle=swiftshader",
            "--enable-unsafe-swiftshader",
            # Software GL only: the GPU-process compositor is pure kernel churn on SwiftShader (measured 1.5x fps).
            # Must become conditional if this container ever gets a real GPU.
            "--disable-gpu-compositing",
            "--ignore-gpu-blocklist",
            "--disable-component-update",
            "--disable-extensions",
            "--disable-sync",
            Pipeline.start_url(s),
        ]

    @staticmethod
    def start_url(s: dict) -> str:
        """What Chromium opens: the guarded shell, the auth relay, or the page."""
        if s.get("page_guard") == "heartbeat":
            return SHELL_URL
        if s.get("page_auth_key"):
            return RELAY_URL
        return expand_page_url(s["page_url"]) or s["page_url"]

    @staticmethod
    def ffmpeg_argv(s: dict, w: int, h: int, audio: bool = False) -> list[str]:
        fps = s["fps"]
        br = s["bitrate_kbps"]
        out = s["ingest_url"].rstrip("/") + "/" + s["stream_key"]
        return [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "warning",
            "-nostats",
            "-progress", "pipe:1",
            "-thread_queue_size", GRAB_QUEUE, "-f", "x11grab", "-draw_mouse", "0", "-framerate", str(fps), "-video_size", f"{w}x{h}", "-i", DISPLAY,
            *(
                # The null sink's monitor is a clocked, always-flowing source
                # (silence when nothing plays), so the ingest never starves.
                ["-thread_queue_size", "512", "-f", "pulse", "-ac", "2", "-ar", "44100", "-i", PULSE_SINK + ".monitor"]
                if audio
                else ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
            ),
            "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-pix_fmt", "yuv420p",
            "-b:v", f"{br}k", "-minrate", f"{br}k", "-maxrate", f"{br}k", "-bufsize", f"{br * 2}k",
            "-x264-params", "nal-hrd=cbr",
            "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
            *(["-af", f"adelay={AUDIO_DELAY_MS}:all=1,aresample=async=1000"] if audio else []),
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            "-f", "flv", out,
        ]

    # ---- helpers

    @staticmethod
    def _wait(cond, timeout_s: float, err: str) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if cond():
                return
            time.sleep(0.25)
        raise RuntimeError(err)

    @staticmethod
    def x_ready() -> bool:
        """The X server accepts connections. Checks the filesystem socket AND
        the Linux abstract one: when /tmp/.X11-unix is not writable for us (it
        is root-owned on the workspace engine) Xvfb serves the abstract socket
        only, and every client (xcb) uses that just as well."""
        num = DISPLAY.rsplit(":", 1)[-1].split(".")[0]
        for addr in (f"/tmp/.X11-unix/X{num}", f"\0/tmp/.X11-unix/X{num}"):
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.settimeout(1)
                sock.connect(addr)
                return True
            except OSError:
                continue
            finally:
                sock.close()
        return False

    @staticmethod
    def cdp_alive() -> bool:
        try:
            cdp_call(cdp_page_ws(), "Runtime.evaluate", {"expression": "1+1"}, timeout=3)
            return True
        except Exception:  # noqa: BLE001 — any failure means "not answering"
            return False

    def _read_progress(self, stream) -> None:
        for line in stream:
            line = line.strip()
            if line.startswith("out_time_us="):
                try:
                    us = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                if us > self.out_time_us:
                    self.out_time_us = us
                    self.last_progress_at = time.monotonic()
                    self.progress_seen = True

    def _read_err(self, stream) -> None:
        for line in stream:
            line = line.strip()
            if line:
                self._on_line(line)

    # ---- health

    def health(self) -> str | None:
        """None when healthy, else a short reason (never contains the key)."""
        if self.xvfb is None or self.xvfb.poll() is not None:
            return "Xvfb exited"
        if self.audio_source == "pulse" and (self.pulse is None or self.pulse.poll() is not None):
            return "PulseAudio exited"
        if self.chromium is None or self.chromium.poll() is not None:
            return "Chromium exited"
        if self.ffmpeg is None or self.ffmpeg.poll() is not None:
            return "ffmpeg exited"
        age = time.monotonic() - self.started_at
        if time.monotonic() - self.last_progress_at > (STARTUP_GRACE_S if not self.progress_seen else STALL_S):
            return "ffmpeg output stalled"
        if age > 5 and not self.cdp_alive():
            return "Chromium page not answering"
        return None

    @property
    def sending(self) -> bool:
        return self.progress_seen and self.ffmpeg is not None and self.ffmpeg.poll() is None

    def ffmpeg_count(self) -> int:
        return 1 if self.ffmpeg is not None and self.ffmpeg.poll() is None else 0

    # ---- page control over CDP (never touches ffmpeg)

    def reload(self) -> None:
        cdp_call(cdp_page_ws(), "Page.reload", {"ignoreCache": True})

    def navigate(self, url: str) -> None:
        cdp_call(cdp_page_ws(), "Page.navigate", {"url": url})

    def navigate_session(self, s: dict) -> None:
        """Point the browser at the session's page (the shell when guarded)."""
        self.navigate(self.start_url(s))

    # ---- stop

    def stop(self) -> None:
        # Order matters: stop the sender first so Chromium dying never
        # produces a half-garbage final frame on a still-live connection.
        for proc in (self.ffmpeg, self.chromium, self.pulse, self.xvfb):
            _kill_group(proc)
        for t in self._threads:
            t.join(timeout=2)
        self.ffmpeg = self.chromium = self.pulse = self.xvfb = None


# --------------------------------------------------------------------------
# the supervisor
# --------------------------------------------------------------------------


class Supervisor:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.session: dict | None = None
        self.pipeline: Pipeline | None = None
        self.state = "idle"
        self.since = time.time()
        self.attempt = 0
        self.next_retry_at: float | None = None  # epoch
        self._next_retry_mono = 0.0
        self.backoff = BACKOFF_MIN_S
        self.last_error: str | None = None
        self.reload_count = 0
        self.last_reload_at: float | None = None
        self._next_reload_mono: float | None = None
        self._healthy_since: float | None = None
        self._last_ffmpeg_line: str | None = None
        self._stop = threading.Event()

    # ---- state helpers

    def _set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.since = time.time()
            log(f"state -> {state}")

    def _record_error(self, text: str) -> None:
        self.last_error = redact(text)[:500]

    def _on_ffmpeg_line(self, line: str) -> None:
        line = redact(line)
        log(f"ffmpeg: {line}")
        self._last_ffmpeg_line = line[:500]

    # ---- API operations

    def put_session(self, new: dict) -> dict:
        with self.lock:
            old = self.session
            if old == new:
                return self.snapshot()
            set_secrets(
                new["stream_key"],
                new["ingest_url"].rstrip("/") + "/" + new["stream_key"],
                new.get("page_auth_key") or "",
            )
            only_page = (
                old is not None
                and self.pipeline is not None
                and all(
                    old[k] == new[k]
                    for k in SESSION_FIELDS
                    if k not in ("page_url", "reload_interval_s", "audio_enabled", "audio_volume")
                )
                and old.get("page_auth_key") == new.get("page_auth_key")
                and old.get("page_auth_secret") == new.get("page_auth_secret")
            )
            # volume/mute is applied in place with pactl; if that fails the
            # pipeline is restarted instead
            if only_page and any(old[k] != new[k] for k in ("audio_enabled", "audio_volume")):
                only_page = self.pipeline.set_audio(new)
            self.session = new
            if only_page:
                # Applied over CDP; ffmpeg and its RTMP connection are untouched.
                try:
                    if old["page_url"] != new["page_url"]:
                        self.pipeline.navigate_session(new)
                except Exception as exc:  # noqa: BLE001
                    self._record_error(f"page update failed: {type(exc).__name__}")
                self._arm_reload()
                self.pipeline.session = new
            else:
                self._teardown()
                self.backoff = BACKOFF_MIN_S
                self.attempt = 0
                self.next_retry_at = None
                self._next_retry_mono = 0.0
                self.last_error = None
                self._set_state("starting")
            return self.snapshot()

    def delete_session(self) -> dict:
        with self.lock:
            self.session = None
            self._teardown()
            set_secrets()
            self.attempt = 0
            self.next_retry_at = None
            self.last_error = None
            self._set_state("idle")
            return self.snapshot()

    def snapshot(self) -> dict:
        with self.lock:
            s = self.session
            return {
                "api_version": API_VERSION,
                "state": self.state,
                "since": self.since,
                "attempt": self.attempt,
                "next_retry_at": self.next_retry_at,
                "last_error": self.last_error,
                "session": (
                    None
                    if s is None
                    else {
                        **{k: s[k] for k in SESSION_FIELDS if k != "stream_key"},
                        "page_auth_secret": s.get("page_auth_secret") or "",
                    }
                ),
                "reload_count": self.reload_count,
                "last_reload_at": self.last_reload_at,
                "ffmpeg_processes": self.pipeline.ffmpeg_count() if self.pipeline else 0,
                "audio_source": self.pipeline.audio_source if self.pipeline else None,
            }

    # ---- internals

    def _teardown(self) -> None:
        if self.pipeline is not None:
            try:
                self.pipeline.stop()
            finally:
                self.pipeline = None
        self._healthy_since = None
        self._next_reload_mono = None

    def _arm_reload(self) -> None:
        s = self.session
        if s and s["reload_interval_s"] > 0:
            self._next_reload_mono = time.monotonic() + s["reload_interval_s"]
        else:
            self._next_reload_mono = None

    def _fail(self, reason: str) -> None:
        self._teardown()
        self.attempt += 1
        detail = self._last_ffmpeg_line if reason in ("ffmpeg exited", "ffmpeg output stalled") else None
        self.last_error = redact(f"{reason}: {detail}" if detail else reason)[:500]
        self._last_ffmpeg_line = None
        self.next_retry_at = time.time() + self.backoff
        self._next_retry_mono = time.monotonic() + self.backoff
        log(f"pipeline failed ({reason}); retry in {self.backoff:.0f}s (attempt {self.attempt})")
        self.backoff = min(self.backoff * 2, BACKOFF_MAX_S)
        self._set_state("retrying")

    def _tick(self) -> None:
        with self.lock:
            if self.session is None:
                return
            now = time.monotonic()
            if self.pipeline is None:
                if now < self._next_retry_mono:
                    return
                if self.state != "retrying":
                    self._set_state("starting")
                pipe = Pipeline(self.session, self._on_ffmpeg_line)
                try:
                    pipe.start()
                except Exception as exc:  # noqa: BLE001
                    self.pipeline = pipe
                    self._fail(f"{redact(str(exc))}")
                    return
                self.pipeline = pipe
                self._arm_reload()
                return
            reason = self.pipeline.health()
            if reason is not None:
                self._fail(reason)
                return
            if self.pipeline.sending:
                self._set_state("sending")
                self.next_retry_at = None
                self.last_error = None
                if self._healthy_since is None:
                    self._healthy_since = now
                elif now - self._healthy_since >= HEALTHY_RESET_S:
                    self.backoff = BACKOFF_MIN_S
                    self.attempt = 0
            if self._next_reload_mono is not None and now >= self._next_reload_mono:
                try:
                    self.pipeline.reload()
                    self.reload_count += 1
                    self.last_reload_at = time.time()
                except Exception as exc:  # noqa: BLE001
                    self._record_error(f"reload failed: {type(exc).__name__}")
                self._arm_reload()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as exc:  # noqa: BLE001 — the loop must never die
                log(f"supervisor tick error: {type(exc).__name__}")
            self._stop.wait(1.0)

    def shutdown(self) -> None:
        self._stop.set()
        with self.lock:
            self._teardown()


# --------------------------------------------------------------------------
# HTTP control API
# --------------------------------------------------------------------------


def make_handler(sup: Supervisor):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # never log request lines/bodies
            return

        def _send(self, code: int, obj: dict) -> None:
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            if self.path == "/healthz":
                self._send(200, {"ok": True, "api_version": API_VERSION})
            elif self.path == "/status":
                self._send(200, sup.snapshot())
            else:
                self._send(404, {"error": "not found"})

        def do_PUT(self):  # noqa: N802
            if self.path != "/session":
                return self._send(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 65536:
                    raise SessionError("body size out of range")
                body = json.loads(self.rfile.read(length))
                session = parse_session(body)
            except SessionError as exc:
                return self._send(400, {"error": str(exc)})
            except (ValueError, UnicodeDecodeError):
                return self._send(400, {"error": "body is not valid JSON"})
            self._send(200, sup.put_session(session))

        def do_DELETE(self):  # noqa: N802
            if self.path != "/session":
                return self._send(404, {"error": "not found"})
            self._send(200, sup.delete_session())

    return Handler


def make_shell_handler(sup: Supervisor):
    """The guarded shell: GET / only, everything else a bare 404."""

    class ShellHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _bare(self, code: int) -> None:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):  # noqa: N802
            if self.path.split("?", 1)[0] != "/":
                return self._bare(404)
            with sup.lock:
                session = sup.session
            html, origin = shell_page(session)
            data = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            frame_src = origin or "'none'"
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                f"frame-src {frame_src}",
            )
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):  # noqa: N802
            self._bare(404)

        do_PUT = do_DELETE = do_PATCH = do_HEAD = do_POST

    return ShellHandler


def relay_target(page_url: str, request_path: str) -> str | None:
    """Upstream URL for a relay request, or None when it must be refused.

    The root request maps to the exact configured URL. Every other path is
    resolved against the configured URL's directory, as a browser would
    resolve a relative URL, and dot segments (also percent-encoded) are
    refused so a request can never climb out of that directory."""
    raw = request_path.split("#", 1)[0]
    path, _, query = raw.partition("?")
    if not path.startswith("/") or path.startswith("//") or "\\" in path or "\x00" in path:
        return None
    if any(seg in ("..", ".") for seg in urllib.parse.unquote(path).split("/")):
        return None
    base = urllib.parse.urlparse(page_url)
    page_path = base.path or "/"
    upstream = page_path if path == "/" else page_path.rsplit("/", 1)[0] + path
    if path == "/" and not query:
        query = base.query  # the configured page's own query (e.g. ?source=live)
    return f"{canonical_origin(base)}{upstream}" + (f"?{query}" if query else "")


HEARTBEAT_SHIM_PATH = "/__aw_heartbeat.js"
# Pages that do not send their own heartbeat (the live Office view) get this
# relay-served script. It posts the heartbeat only while the page itself
# reports REAL live data (window.__office: live source, stream connected,
# upstream ok), so the cover stays up on an outage, a demo or an error page.
HEARTBEAT_SHIM = (
    "(function(){setInterval(function(){try{var o=window.__office,s=o&&o.state;"
    "if(s&&s.source==='live'&&s.connection==='live'&&s.upstream==='ok')"
    "parent.postMessage({aw:'heartbeat'},'" + SHELL_URL.rstrip("/") + "')}catch(e){}},2000)})();"
)
_HEAD_RE = re.compile(rb"</head\s*>", re.IGNORECASE)


def strip_frame_ancestors(csp: str) -> str:
    """CSP without any frame-ancestors directive: the relay origin is ours and
    is framed by our own shell, which the upstream cannot know about. The
    header is a comma-separated policy list; each policy is filtered on its
    own so one policy's other directives survive another's removal."""
    policies = []
    for policy in csp.split(","):
        kept = [d.strip() for d in policy.split(";")
                if d.strip() and not d.strip().lower().startswith("frame-ancestors")]
        if kept:
            policies.append("; ".join(kept))
    return ", ".join(policies)


def inject_heartbeat(html: bytes) -> bytes:
    tag = f'<script src="{HEARTBEAT_SHIM_PATH}"></script>'.encode()
    if _HEAD_RE.search(html):
        return _HEAD_RE.sub(lambda m: tag + m.group(0), html, count=1)
    return tag + html


def make_relay_handler(sup: Supervisor):
    """The auth relay: GET only, adds X-Api-Key, never follows a redirect.

    Everything that is not a clean 2xx from the exact upstream collapses into
    a bare error with no body, so the framed page never loads, no heartbeat
    flows and the shell keeps its cover up (fail closed)."""

    class RelayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):  # request lines carry paths: never log
            return

        def _bare(self, code: int) -> None:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):  # noqa: N802
            with sup.lock:
                session = sup.session
            key = session.get("page_auth_key") if session else None
            page = expand_page_url(session["page_url"]) if session else None
            if not key or not page:
                return self._bare(404)
            if self.path == HEARTBEAT_SHIM_PATH:
                data = HEARTBEAT_SHIM.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return self.wfile.write(data)
            if "text/event-stream" in self.headers.get("Accept", ""):
                # The relay buffers whole bodies, so a stream could never deliver a frame. Answer with an
                # empty, closed stream: EventSource reconnects by itself without re-arming the Office's
                # first-frame timer, which then falls back to polling (a 404 would make Office re-open the
                # stream and reset that timer every time, so polling would never start).
                data = b"retry: 3000\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return self.wfile.write(data)
            target = relay_target(page, self.path)
            if target is None:
                return self._bare(404)
            u = urllib.parse.urlparse(target)
            conn = None
            try:
                # http.client never follows redirects, so the key cannot be
                # re-sent to another host.
                conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=RELAY_TIMEOUT_S)
                conn.request(
                    "GET",
                    u.path + (f"?{u.query}" if u.query else ""),
                    headers={
                        "X-Api-Key": key,
                        "User-Agent": RELAY_USER_AGENT,
                        "Accept": self.headers.get("Accept", "*/*"),
                        "Accept-Encoding": "identity",
                    },
                )
                resp = conn.getresponse()
                if not 200 <= resp.status < 300:
                    return self._bare(502)
                data = resp.read(RELAY_MAX_BYTES + 1)
                if len(data) > RELAY_MAX_BYTES:
                    return self._bare(502)
                headers = [(h, resp.getheader(h)) for h in RELAY_PASS_HEADERS if resp.getheader(h)]
                headers = [(h, strip_frame_ancestors(v) if h == "content-security-policy" else v) for h, v in headers]
                headers = [(h, v) for h, v in headers if v]
                if self.path.split("?", 1)[0] == "/" and "text/html" in (resp.getheader("content-type") or ""):
                    data = inject_heartbeat(data)
            except (OSError, http.client.HTTPException, ValueError):
                return self._bare(502)
            finally:
                if conn is not None:
                    conn.close()
            self.send_response(200)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):  # noqa: N802
            self._bare(404)

        do_PUT = do_DELETE = do_PATCH = do_HEAD = do_POST

    return RelayHandler


def main() -> None:
    sup = Supervisor()
    threading.Thread(target=sup.run, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), make_handler(sup))
    shell_server = ThreadingHTTPServer(("127.0.0.1", SHELL_PORT), make_shell_handler(sup))
    threading.Thread(target=shell_server.serve_forever, daemon=True).start()
    relay_server = ThreadingHTTPServer(("127.0.0.1", RELAY_PORT), make_relay_handler(sup))
    threading.Thread(target=relay_server.serve_forever, daemon=True).start()

    def _term(*_):
        sup.shutdown()
        threading.Thread(target=server.shutdown, daemon=True).start()
        threading.Thread(target=shell_server.shutdown, daemon=True).start()
        threading.Thread(target=relay_server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    log(f"browser-streamer supervisor listening on :{PORT} (api_version {API_VERSION})")
    server.serve_forever()


if __name__ == "__main__":
    main()
