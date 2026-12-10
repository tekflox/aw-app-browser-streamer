"""Unit tests for container/supervisor.py: no docker, no Chromium, no ffmpeg.

The pipeline is replaced by a fake so the state machine, backoff, session
handling and the redaction rules are what is under test.
"""
import json
import threading
import urllib.request

import pytest

import supervisor as sup

KEY = "fake-key-ABC123"
GOOD = {
    "page_url": "https://example.com/",
    "ingest_url": "rtmps://a.example/live2",
    "stream_key": KEY,
    "reload_interval_s": 0,
    "resolution": "1280x720",
    "fps": 30,
    "bitrate_kbps": 4500,
    "audio_enabled": True,
    "audio_volume": 100,
    "page_guard": "off",
}


@pytest.fixture(autouse=True)
def _clean_secrets():
    sup.set_secrets()
    yield
    sup.set_secrets()


class FakePipeline:
    instances = []
    fail_start = None
    health_reason = None
    audio_ok = True

    def __init__(self, session, on_line):
        self.session = session
        self.on_line = on_line
        self.sending = True
        self.reloads = 0
        self.navigated = []
        self.stopped = False
        self.audio_source = "pulse"
        self.audio_calls = []
        FakePipeline.instances.append(self)

    def start(self):
        if FakePipeline.fail_start:
            raise RuntimeError(FakePipeline.fail_start)

    def health(self):
        return FakePipeline.health_reason

    def reload(self):
        self.reloads += 1

    def navigate(self, url):
        self.navigated.append(url)

    navigate_session = sup.Pipeline.navigate_session
    start_url = staticmethod(sup.Pipeline.start_url)

    def set_audio(self, session):
        self.audio_calls.append((session["audio_enabled"], session["audio_volume"]))
        return FakePipeline.audio_ok

    def stop(self):
        self.stopped = True

    def ffmpeg_count(self):
        return 0 if self.stopped else 1


@pytest.fixture
def s(monkeypatch):
    FakePipeline.instances = []
    FakePipeline.fail_start = None
    FakePipeline.health_reason = None
    FakePipeline.audio_ok = True
    monkeypatch.setattr(sup, "Pipeline", FakePipeline)
    return sup.Supervisor()


def test_parse_session_ok_and_errors_never_echo_values():
    assert sup.parse_session(dict(GOOD))["fps"] == 30
    bad = [
        ([], "JSON object"),
        ({k: v for k, v in GOOD.items() if k != "fps"}, "missing field fps"),
        ({**GOOD, "page_url": "ftp://x"}, "page_url"),
        ({**GOOD, "ingest_url": "http://x"}, "ingest_url"),
        ({**GOOD, "stream_key": ""}, "stream_key"),
        ({**GOOD, "fps": 999}, "fps"),
        ({**GOOD, "fps": True}, "fps"),
        ({**GOOD, "resolution": "10x10"}, "resolution"),
        ({**GOOD, "audio_volume": 201}, "audio_volume"),
        ({**GOOD, "audio_volume": -1}, "audio_volume"),
        ({**GOOD, "page_guard": "on"}, "page_guard"),
        ({**GOOD, "audio_volume": True}, "audio_volume"),
        ({**GOOD, "audio_enabled": "yes"}, "audio_enabled"),
        ({k: v for k, v in GOOD.items() if k != "audio_volume"}, "missing field audio_volume"),
    ]
    for body, fragment in bad:
        with pytest.raises(sup.SessionError) as exc:
            sup.parse_session(body)
        assert fragment in str(exc.value) and KEY not in str(exc.value)


def test_redact_exact_and_url_encoded():
    sup.set_secrets("ab/cd", "")
    assert sup.redact("rtmp://h/live/ab/cd and ab%2Fcd") == "rtmp://h/live/*** and ***"
    sup.set_secrets()
    assert sup.redact("untouched") == "untouched"


def test_ffmpeg_argv_shape_cbr_keyframe_audio():
    argv = sup.Pipeline.ffmpeg_argv(GOOD, 1280, 720)
    j = " ".join(argv)
    assert argv[-1] == f"rtmps://a.example/live2/{KEY}"
    assert "-loglevel warning" in j and "-hide_banner" in j
    assert "-b:v 4500k -minrate 4500k -maxrate 4500k" in j and "nal-hrd=cbr" in j
    assert "-g 60" in j and "anullsrc" in j and "-c:a aac" in j and "-b:a 128k" in j and "-draw_mouse 0" in j
    assert sup.Pipeline.chromium_argv(GOOD, 1280, 720)[-1] == GOOD["page_url"]


def test_software_render_flags_and_grab_queue():
    ch = sup.Pipeline.chromium_argv(GOOD, 1280, 720)
    assert "--use-angle=swiftshader" in ch and "--disable-gpu-compositing" in ch
    for audio in (False, True):
        ff = sup.Pipeline.ffmpeg_argv(GOOD, 1280, 720, audio=audio)
        i = ff.index("x11grab")
        assert ff[i - 3:i] == ["-thread_queue_size", sup.GRAB_QUEUE, "-f"]
        assert int(sup.GRAB_QUEUE) * 1920 * 1080 * 4 <= 512 * 2**20  # raw-frame queue stays far below the 4 GiB limit


def test_put_session_starts_and_is_idempotent(s):
    snap = s.put_session(dict(GOOD))
    assert snap["state"] == "starting" and "stream_key" not in json.dumps(snap)
    s._tick()
    s._tick()
    assert s.state == "sending" and len(FakePipeline.instances) == 1
    s.put_session(dict(GOOD))  # identical: no-op
    assert len(FakePipeline.instances) == 1 and not FakePipeline.instances[0].stopped


def test_page_only_change_applies_over_cdp_without_restart(s):
    s.put_session(dict(GOOD))
    s._tick()
    s._tick()
    pipe = FakePipeline.instances[0]
    s.put_session({**GOOD, "page_url": "https://example.com/other", "reload_interval_s": 30})
    assert pipe.navigated == ["https://example.com/other"] and not pipe.stopped
    assert len(FakePipeline.instances) == 1 and s._next_reload_mono is not None
    s.put_session({**GOOD, "fps": 24})  # anything else restarts the pipeline
    assert pipe.stopped
    s._tick()
    assert len(FakePipeline.instances) == 2


def test_navigate_failure_is_recorded_without_value(s):
    s.put_session(dict(GOOD))
    s._tick()
    s._tick()
    s.pipeline.navigate = lambda url: (_ for _ in ()).throw(RuntimeError("x"))
    s.put_session({**GOOD, "page_url": "https://example.com/z"})
    assert "page update failed" in s.last_error


def test_failure_backoff_doubles_to_cap_and_one_pipeline_at_a_time(s, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(sup.time, "monotonic", lambda: clock[0])
    s.put_session(dict(GOOD))
    s._tick()
    delays = []
    for _ in range(8):
        FakePipeline.health_reason = "ffmpeg exited"
        s._tick()
        assert s.state == "retrying" and s.pipeline is None
        delays.append(s.next_retry_at - sup.time.time())
        FakePipeline.health_reason = None
        s._tick()  # before the retry time: nothing starts
        assert s.pipeline is None
        clock[0] += s.backoff + 100
        s._tick()
        assert s.pipeline is not None
    rounded = [round(d) for d in delays]
    assert rounded[:4] == [2, 4, 8, 16] and max(rounded) == 60
    assert all(sum(1 for p in FakePipeline.instances if not p.stopped) <= 1 for _ in [0])


def test_start_failure_is_retried_and_redacted(s):
    FakePipeline.fail_start = f"cannot open {KEY}"
    s.put_session(dict(GOOD))
    s._tick()
    assert s.state == "retrying" and KEY not in s.last_error and "***" in s.last_error


def test_ffmpeg_line_surfaces_only_on_failure_and_is_redacted(s):
    s.put_session(dict(GOOD))
    s._tick()
    s._tick()
    s._on_ffmpeg_line(f"Error opening rtmps://a.example/live2/{KEY}")
    assert s.last_error is None
    FakePipeline.health_reason = "ffmpeg exited"
    s._tick()
    assert "ffmpeg exited" in s.last_error and KEY not in s.last_error


def test_healthy_long_enough_resets_backoff(s, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(sup.time, "monotonic", lambda: clock[0])
    s.put_session(dict(GOOD))
    s._tick()
    FakePipeline.health_reason = "ffmpeg exited"
    s._tick()
    FakePipeline.health_reason = None
    clock[0] += 100
    s._tick()
    s._tick()
    assert s.attempt == 1 and s.backoff == 4
    clock[0] += sup.HEALTHY_RESET_S + 1
    s._tick()
    assert s.attempt == 0 and s.backoff == sup.BACKOFF_MIN_S


def test_reload_timer(s, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(sup.time, "monotonic", lambda: clock[0])
    s.put_session({**GOOD, "reload_interval_s": 30})
    s._tick()
    s._tick()
    clock[0] += 31
    s._tick()
    assert s.pipeline.reloads == 1 and s.reload_count == 1
    clock[0] += 5
    s._tick()
    assert s.pipeline.reloads == 1  # interval not elapsed again
    s.pipeline.reload = lambda: (_ for _ in ()).throw(RuntimeError("x"))
    clock[0] += 31
    s._tick()
    assert "reload failed" in s.last_error


def test_reload_zero_never_reloads(s, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(sup.time, "monotonic", lambda: clock[0])
    s.put_session(dict(GOOD))
    s._tick()
    s._tick()
    clock[0] += 100000
    s._tick()
    assert s.pipeline.reloads == 0


def test_delete_session_goes_idle_and_stops_everything(s):
    s.put_session(dict(GOOD))
    s._tick()
    pipe = s.pipeline
    snap = s.delete_session()
    assert snap["state"] == "idle" and pipe.stopped and s.pipeline is None
    s._tick()  # a late tick must not restart anything
    assert len(FakePipeline.instances) == 1
    assert sup.redact(KEY) == KEY  # secrets forgotten


def test_run_loop_survives_tick_errors_and_shutdown(s):
    calls = []

    def boom():
        calls.append(1)
        s._stop.set()
        raise RuntimeError("x")

    s._tick = boom
    s.run()
    assert calls == [1]
    s.shutdown()


def test_http_api_end_to_end(s):
    server = sup.ThreadingHTTPServer(("127.0.0.1", 0), sup.make_handler(s))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(method, path, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        assert call("GET", "/healthz") == (200, {"ok": True, "api_version": sup.API_VERSION})
        assert call("GET", "/nope")[0] == 404
        assert call("PUT", "/nope", GOOD)[0] == 404 and call("DELETE", "/nope")[0] == 404
        code, body = call("PUT", "/session", {**GOOD, "fps": 999})
        assert code == 400 and "fps" in body["error"] and KEY not in json.dumps(body)
        assert call("PUT", "/session", raw=b"{not json")[0] == 400
        assert call("PUT", "/session", raw=b"")[0] == 400
        code, body = call("PUT", "/session", GOOD)
        assert code == 200 and KEY not in json.dumps(body)
        code, body = call("GET", "/status")
        assert body["session"]["page_url"] == GOOD["page_url"] and "stream_key" not in body["session"]
        assert call("DELETE", "/session")[1]["state"] == "idle"
    finally:
        server.shutdown()


def test_pipeline_health_and_helpers(monkeypatch):
    class P:
        def __init__(self, alive=True):
            self.alive = alive
            self.pid = 1

        def poll(self):
            return None if self.alive else 1

    pl = sup.Pipeline(dict(GOOD), lambda line: None)
    assert pl.health() == "Xvfb exited" and not pl.sending and pl.ffmpeg_count() == 0
    pl.xvfb, pl.chromium, pl.ffmpeg = P(), P(False), P()
    assert pl.health() == "Chromium exited"
    pl.chromium = P()
    pl.ffmpeg = P(False)
    assert pl.health() == "ffmpeg exited"
    pl.ffmpeg = P()
    monkeypatch.setattr(sup.Pipeline, "cdp_alive", staticmethod(lambda: False))
    pl.last_progress_at = sup.time.monotonic()
    pl.started_at = sup.time.monotonic() - 10
    assert pl.health() == "Chromium page not answering"
    monkeypatch.setattr(sup.Pipeline, "cdp_alive", staticmethod(lambda: True))
    assert pl.health() is None and pl.ffmpeg_count() == 1
    pl.last_progress_at -= sup.STARTUP_GRACE_S + 1
    assert pl.health() == "ffmpeg output stalled"
    pl.progress_seen = True
    assert pl.sending
    # progress parsing only moves forward and ignores junk
    import io

    pl._read_progress(io.StringIO("out_time_us=5\nout_time_us=abc\nout_time_us=3\nframe=1\n"))
    assert pl.out_time_us == 5
    lines = []
    pl._on_line = lines.append
    pl._read_err(io.StringIO("a\n\nb\n"))
    assert lines == ["a", "b"]
    with pytest.raises(RuntimeError, match="nope"):
        sup.Pipeline._wait(lambda: False, 0.01, "nope")


def test_websocket_helpers_roundtrip():
    import socket

    a, b = socket.socketpair()
    try:
        payload = b"x" * 200
        a.sendall(b"\x81\x7e" + len(payload).to_bytes(2, "big") + payload)
        assert sup._ws_read_frame(b) == (1, payload)
        a.sendall(b"\x81\x05hello")
        assert sup._ws_read_frame(b) == (1, b"hello")
        a.close()
        with pytest.raises(ConnectionError):
            sup._ws_read_frame(b)
    finally:
        b.close()


def test_kill_group_none_and_dead_process():
    sup._kill_group(None)
    import subprocess

    p = subprocess.Popen(["sleep", "30"], start_new_session=True)
    sup._kill_group(p)
    assert p.poll() is not None
    sup._kill_group(p)  # already reaped: must not raise


def test_audio_argv_pulse_vs_silent_fallback():
    on = " ".join(sup.Pipeline.ffmpeg_argv(GOOD, 1280, 720, audio=True))
    assert "-f pulse" in on and "streamer.monitor" in on and "anullsrc" not in on
    assert f"adelay={sup.AUDIO_DELAY_MS}:all=1" in on and "-c:a aac -b:a 128k -ar 44100 -ac 2" in on
    off = " ".join(sup.Pipeline.ffmpeg_argv(GOOD, 1280, 720))
    assert "anullsrc" in off and "pulse" not in off
    assert "--mute-audio" not in sup.Pipeline.chromium_argv(GOOD, 1280, 720)


@pytest.mark.parametrize(
    "enabled, vol, want",
    [(True, 100, (100, False)), (True, 0, (0, True)), (False, 150, (150, True)), (True, 200, (200, False))],
)
def test_effective_sink_state_mute_rules(enabled, vol, want):
    assert sup.effective_sink_state({"audio_enabled": enabled, "audio_volume": vol}) == want


def test_apply_sink_state_uses_db_not_cubic_percent(monkeypatch):
    calls = []
    monkeypatch.setattr(sup, "pactl", lambda *a, **k: calls.append(a) or True)
    assert sup.apply_sink_state({"audio_enabled": True, "audio_volume": 50})
    assert calls[0] == ("set-sink-volume", "streamer", "-6.02dB") and calls[1][-1] == "0"
    calls.clear()
    sup.apply_sink_state({"audio_enabled": True, "audio_volume": 200})
    assert calls[0][-1] == "6.02dB"
    calls.clear()
    sup.apply_sink_state({"audio_enabled": False, "audio_volume": 100})
    assert calls[0][-1] == "0.00dB" and calls[1][-1] == "1"
    calls.clear()
    sup.apply_sink_state({"audio_enabled": True, "audio_volume": 0})
    assert calls[0][-1] == "-60dB" and calls[1][-1] == "1"
    monkeypatch.setattr(sup, "pactl", lambda *a, **k: False)
    assert not sup.apply_sink_state(dict(GOOD))


def test_pactl_wrapper(monkeypatch):
    class R:
        returncode = 0

    monkeypatch.setattr(sup.subprocess, "run", lambda *a, **k: R())
    assert sup.pactl("info")
    R.returncode = 1
    assert not sup.pactl("info")

    def boom(*a, **k):
        raise FileNotFoundError

    monkeypatch.setattr(sup.subprocess, "run", boom)
    assert not sup.pactl("info")


def test_audio_change_is_applied_live_without_restart(s):
    s.put_session(dict(GOOD))
    s._tick()
    s._tick()
    pipe = FakePipeline.instances[0]
    s.put_session({**GOOD, "audio_volume": 50})
    s.put_session({**GOOD, "audio_volume": 50, "audio_enabled": False})
    assert pipe.audio_calls == [(True, 50), (False, 50)]
    assert not pipe.stopped and len(FakePipeline.instances) == 1


def test_audio_change_restarts_pipeline_when_pactl_cannot_apply_it(s):
    s.put_session(dict(GOOD))
    s._tick()
    s._tick()
    FakePipeline.audio_ok = False
    s.put_session({**GOOD, "audio_volume": 10})
    assert FakePipeline.instances[0].stopped
    s._tick()
    assert len(FakePipeline.instances) == 2


def test_snapshot_reports_audio_source(s):
    assert s.snapshot()["audio_source"] is None
    s.put_session(dict(GOOD))
    s._tick()
    assert s.snapshot()["audio_source"] == "pulse"
    assert s.snapshot()["session"]["audio_volume"] == 100


class _Proc:
    def __init__(self, alive=True):
        self.alive, self.pid = alive, 1

    def poll(self):
        return None if self.alive else 1


def test_start_audio_success_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(sup, "PULSE_DIR", str(tmp_path / "p"))
    monkeypatch.setattr(sup.subprocess, "Popen", lambda *a, **k: _Proc())
    monkeypatch.setattr(sup, "pactl", lambda *a, **k: True)
    pl = sup.Pipeline(dict(GOOD), lambda line: None)
    pl.start_audio()
    assert pl.audio_source == "pulse" and pl.pulse is not None
    assert pl.set_audio(dict(GOOD))
    # sink setup fails -> silent fallback, no half-started daemon left behind
    killed = []
    monkeypatch.setattr(sup, "_kill_group", lambda p, *a: killed.append(p))
    monkeypatch.setattr(sup, "pactl", lambda *a, **k: False)
    monkeypatch.setattr(sup.Pipeline, "_wait", staticmethod(lambda c, t, e: None))
    pl2 = sup.Pipeline(dict(GOOD), lambda line: None)
    pl2.start_audio()
    assert pl2.audio_source == "silent" and pl2.pulse is None and killed
    assert not pl2.set_audio(dict(GOOD))
    # pulseaudio binary missing -> same fallback
    def nobin(*a, **k):
        raise FileNotFoundError

    monkeypatch.setattr(sup.subprocess, "Popen", nobin)
    pl3 = sup.Pipeline(dict(GOOD), lambda line: None)
    pl3.start_audio()
    assert pl3.audio_source == "silent"


def test_health_reports_pulse_exit():
    pl = sup.Pipeline(dict(GOOD), lambda line: None)
    pl.xvfb, pl.chromium, pl.ffmpeg = _Proc(), _Proc(), _Proc()
    pl.audio_source = "pulse"
    pl.pulse = _Proc(False)
    assert pl.health() == "PulseAudio exited"


def test_x_ready_accepts_filesystem_or_abstract_socket(monkeypatch):
    seen = []

    class FakeSock:
        def __init__(self, *a):
            pass

        def settimeout(self, t):
            pass

        def connect(self, addr):
            seen.append(addr)
            if not addr.startswith("\0"):
                raise OSError("no file socket")

        def close(self):
            pass

    monkeypatch.setattr(sup.socket, "socket", FakeSock)
    monkeypatch.setattr(sup, "DISPLAY", ":99")
    assert sup.Pipeline.x_ready()
    assert seen == ["/tmp/.X11-unix/X99", "\0/tmp/.X11-unix/X99"]

    class Dead(FakeSock):
        def connect(self, addr):
            raise OSError("refused")

    monkeypatch.setattr(sup.socket, "socket", Dead)
    assert not sup.Pipeline.x_ready()


# ---- guarded shell (page_guard=heartbeat)

GUARDED = {**GOOD, "page_guard": "heartbeat", "page_url": "http://{workspace_host}:9432/"}


def test_expand_page_url(monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOST", "aw-remote-host-workspace")
    assert sup.expand_page_url("http://{workspace_host}:9432/") == "http://aw-remote-host-workspace:9432/"
    assert sup.expand_page_url("https://example.com/") == "https://example.com/"
    for bad in ("", "a/b", "evil.com\"><script>", "h ost"):
        monkeypatch.setenv("AW_WORKSPACE_HOST", bad)
        assert sup.expand_page_url("http://{workspace_host}:9432/") is None
    monkeypatch.delenv("AW_WORKSPACE_HOST")
    assert sup.expand_page_url("http://{workspace_host}/") is None


def test_chromium_opens_shell_only_when_guarded():
    assert sup.Pipeline.chromium_argv(GUARDED, 1280, 720)[-1] == sup.SHELL_URL
    assert sup.Pipeline.chromium_argv(GOOD, 1280, 720)[-1] == GOOD["page_url"]


def test_shell_page_framed_origin_and_unset_host(monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOST", "ws-host")
    html, origin = sup.shell_page(GUARDED)
    assert origin == "http://ws-host:9432" and '"http://ws-host:9432/"' in html
    assert sup.COVER_TEXT in html and "ws-host" in html and KEY not in html
    monkeypatch.delenv("AW_WORKSPACE_HOST")
    html, origin = sup.shell_page(GUARDED)
    assert origin is None and "var SRC=null" in html and "ws-host" not in html
    html, origin = sup.shell_page(None)
    assert origin is None and "var SRC=null" in html
    html, origin = sup.shell_page(GOOD)  # guard off: never frames anything
    assert origin is None


def test_shell_page_script_injection_is_escaped(monkeypatch):
    s = {**GUARDED, "page_url": "http://h.example/</script><script>alert(1)</script>"}
    html, _ = sup.shell_page(s)
    assert "</script><script>alert" not in html


def test_shell_listener_serves_root_only(s, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOST", "ws-host")
    s.put_session(dict(GUARDED))
    server = sup.ThreadingHTTPServer(("127.0.0.1", 0), sup.make_shell_handler(s))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(method, path, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), dict(e.headers)

    try:
        code, body, headers = call("GET", "/")
        assert code == 200 and "http://ws-host:9432/" in body and KEY not in body
        assert "frame-src http://ws-host:9432" in headers["Content-Security-Policy"]
        assert headers["Cache-Control"] == "no-store"
        assert call("GET", "/healthz")[0] == 404 and call("GET", "/status")[0] == 404
        for m in ("POST", "PUT", "DELETE"):
            assert call(m, "/")[0] == 404
        s.delete_session()
        assert "http://ws-host" not in call("GET", "/")[1]
    finally:
        server.shutdown()


def test_shell_origin_is_canonical_like_the_browser(monkeypatch):
    for url, want in (
        ("https://Example.com:443/x", "https://example.com"),
        ("http://EXAMPLE.com:80/", "http://example.com"),
        ("http://Host:9432/", "http://host:9432"),
        ("http://[::1]:8080/", "http://[::1]:8080"),
    ):
        _, origin = sup.shell_page({**GUARDED, "page_url": url})
        assert origin == want, url


def test_shell_covers_again_when_the_frame_loads_a_new_document():
    html, _ = sup.shell_page({**GUARDED, "page_url": "http://h.example/"})
    assert 'addEventListener("load",function(){last=0;cover.className=""})' in html


def test_unresolvable_workspace_host_is_a_setup_error(monkeypatch):
    monkeypatch.delenv("AW_WORKSPACE_HOST", raising=False)
    with pytest.raises(sup.SessionError, match="AW_WORKSPACE_HOST"):
        sup.parse_session({**GUARDED})
    monkeypatch.setenv("AW_WORKSPACE_HOST", "ws-host")
    assert sup.parse_session({**GUARDED})["page_guard"] == "heartbeat"


# ---- auth relay (page_auth_key)

PAGE_KEY = "page-key-XYZ789"
AUTHED = {**GOOD, "page_guard": "heartbeat", "page_url": "https://api.example.com/api/apps/office/broadcast/",
          "page_auth_key": PAGE_KEY, "page_auth_secret": "office_key"}


def test_parse_session_page_auth_key_rules():
    assert sup.parse_session(dict(GOOD))["page_auth_key"] is None
    assert sup.parse_session(dict(AUTHED))["page_auth_key"] == PAGE_KEY
    q = {**AUTHED, "page_url": "https://api.example.com/api/apps/the-aw-office/?source=live"}
    assert sup.parse_session(q)["page_auth_key"] == PAGE_KEY  # a query is fine
    for patch, field in (
        ({"page_url": "http://api.example.com/b/"}, "https"),
        ({"page_guard": "off"}, "heartbeat"),
        ({"page_url": "https://api.example.com/b/#x"}, "fragment"),
        ({"page_auth_key": ""}, "page_auth_key"),
        ({"page_auth_key": 5}, "page_auth_key"),
    ):
        with pytest.raises(sup.SessionError) as e:
            sup.parse_session({**AUTHED, **patch})
        assert field in str(e.value) and PAGE_KEY not in str(e.value)


def test_authed_session_frames_and_opens_the_relay_not_the_remote_page():
    html, origin = sup.shell_page(AUTHED)
    assert origin == f"http://127.0.0.1:{sup.RELAY_PORT}"
    assert "api.example.com" not in html and PAGE_KEY not in html
    assert sup.Pipeline.start_url(AUTHED) == sup.SHELL_URL
    assert sup.Pipeline.start_url({**AUTHED, "page_guard": "off"}) == sup.RELAY_URL


def test_key_is_write_only_and_redacted(s):
    s.put_session(sup.parse_session(dict(AUTHED)))
    snap = s.snapshot()
    assert snap["session"]["page_auth_secret"] == "office_key"
    assert PAGE_KEY not in json.dumps(snap) and "page_auth_key" not in snap["session"]
    assert sup.redact(f"boom {PAGE_KEY}") == "boom ***"


def test_changing_only_the_key_restarts_the_pipeline(s):
    s.put_session(sup.parse_session(dict(AUTHED)))
    s._tick()
    first = s.pipeline
    s.put_session(sup.parse_session({**AUTHED, "page_auth_key": "rotated-key"}))
    assert first.stopped and s.pipeline is None


def test_relay_target_stays_inside_the_prefix():
    page = "https://api.example.com/api/apps/office/broadcast/"
    t = sup.relay_target
    assert t(page, "/") == "https://api.example.com/api/apps/office/broadcast/"
    # a page URL that is a file: root = the exact URL, resources = its directory
    f = "https://example.com/view/live.html"
    assert t(f, "/") == "https://example.com/view/live.html"
    assert t(f, "/state") == "https://example.com/view/state"
    assert t("https://example.com", "/") == "https://example.com/"
    q = "https://api.example.com/api/apps/the-aw-office/?source=live"
    assert t(q, "/") == q  # root keeps the configured query
    assert t(q, "/api/poll?source=live") == "https://api.example.com/api/apps/the-aw-office/api/poll?source=live"
    assert t(page, "/state?x=1") == "https://api.example.com/api/apps/office/broadcast/state?x=1"
    assert t("https://h.example/", "/a.js") == "https://h.example/a.js"
    for bad in ("/../x", "/%2e%2e/x", "/a/%2E%2E/b", "//evil.com/", "x", "/a\\b", "/./"):
        assert t(page, bad) is None


class _Upstream:
    """A stand-in for the remote edge: records requests, answers from a script."""

    def __init__(self, monkeypatch, status=200, headers=None, body=b"<html>ok</html>", exc=None):
        self.requests = []
        up = self

        class Conn:
            def __init__(self, host, port, timeout=None):
                up.host, up.port = host, port

            def request(self, method, path, headers=None):
                if exc:
                    raise exc
                up.requests.append((method, path, headers))

            def getresponse(self):
                class R:
                    status = up_status

                    def getheader(self, name):
                        return (headers or {}).get(name)

                    def read(self, n=None):
                        return body[:n] if n else body

                return R()

            def close(self):
                pass

        up_status = status
        monkeypatch.setattr(sup.http.client, "HTTPSConnection", Conn)


def _relay(s):
    server = sup.ThreadingHTTPServer(("127.0.0.1", 0), sup.make_relay_handler(s))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def call(method, path, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    return server, call


def test_relay_adds_the_key_and_passes_a_clean_response(s, monkeypatch):
    up = _Upstream(monkeypatch, headers={"content-type": "text/html", "Set-Cookie": "a=b",
                                         "content-security-policy": "frame-ancestors http://127.0.0.1:8081"})
    s.put_session(sup.parse_session(dict(AUTHED)))
    server, call = _relay(s)
    try:
        code, body, headers = call("GET", "/state?q=1")
        assert code == 200 and body == b"<html>ok</html>"
        assert not any(k.lower() == "content-security-policy" for k in headers)  # only frame-ancestors: dropped
        assert "Set-Cookie" not in headers
        (method, path, sent), = up.requests
        assert (method, path) == ("GET", "/api/apps/office/broadcast/state?q=1")
        assert sent["X-Api-Key"] == PAGE_KEY and "Mozilla" in sent["User-Agent"]
        assert up.host == "api.example.com" and up.port == 443
        assert PAGE_KEY not in json.dumps({k: v for k, v in sent.items() if k != "X-Api-Key"})
    finally:
        server.shutdown()


def test_relay_keeps_other_csp_directives_and_injects_the_heartbeat_into_the_root_page(s, monkeypatch):
    up = _Upstream(monkeypatch, headers={"content-type": "text/html; charset=utf-8",
                                         "content-security-policy": "frame-ancestors 'self'; img-src 'self'"},
                   body=b"<html><head><title>x</title></head><body></body></html>")
    s.put_session(sup.parse_session({**AUTHED, "page_url": "https://api.example.com/o/?source=live"}))
    server, call = _relay(s)
    try:
        code, body, headers = call("GET", "/")
        assert code == 200 and up.requests[0][1] == "/o/?source=live"
        assert body.count(b'<script src="/__aw_heartbeat.js"></script></head>') == 1
        assert headers["Content-Length"] == str(len(body))
        assert headers["content-security-policy"] == "img-src 'self'"
        # sub-resources are not rewritten
        _, sub, _ = call("GET", "/app.js")
        assert b"__aw_heartbeat" not in sub
        # the shim is served by the relay itself, never fetched upstream
        n = len(up.requests)
        code, js, h = call("GET", "/__aw_heartbeat.js")
        assert code == 200 and b"s.source==='live'" in js and b"http://127.0.0.1:8081" in js
        assert len(up.requests) == n and PAGE_KEY.encode() not in js
    finally:
        server.shutdown()


def test_csp_policy_list_is_filtered_per_policy():
    f = sup.strip_frame_ancestors
    assert f("frame-ancestors 'self', img-src 'none'") == "img-src 'none'"
    assert f("img-src 'self'; frame-ancestors 'self', script-src 'self'") == "img-src 'self', script-src 'self'"
    assert f("frame-ancestors 'self'") == ""


def test_shell_frames_the_relay_with_the_configured_query():
    q = {**AUTHED, "page_url": "https://api.example.com/o/?source=live&n=5"}
    assert f'"http://127.0.0.1:{sup.RELAY_PORT}/?source=live&n=5"' in sup.shell_page(q)[0].replace("\\u0026", "&")
    assert f'"http://127.0.0.1:{sup.RELAY_PORT}/"' in sup.shell_page(AUTHED)[0]


def test_relay_answers_event_streams_with_an_empty_closed_stream_without_calling_upstream(s, monkeypatch):
    up = _Upstream(monkeypatch)
    s.put_session(sup.parse_session(dict(AUTHED)))
    server, call = _relay(s)
    try:
        code, body, h = call("GET", "/api/stream", headers={"Accept": "text/event-stream"})
        assert code == 200 and h["Content-Type"] == "text/event-stream" and b"data:" not in body and b"event:" not in body
        assert up.requests == []
    finally:
        server.shutdown()


@pytest.mark.parametrize("status", [301, 302, 401, 403, 404, 500])
def test_relay_collapses_every_non_2xx_to_a_bare_502(s, monkeypatch, status):
    _Upstream(monkeypatch, status=status, headers={"Location": "https://other.example/"}, body=b"leak")
    s.put_session(sup.parse_session(dict(AUTHED)))
    server, call = _relay(s)
    try:
        code, body, headers = call("GET", "/")
        assert code == 502 and body == b"" and "Location" not in headers
    finally:
        server.shutdown()


def test_relay_unreachable_upstream_is_a_bare_502(s, monkeypatch):
    _Upstream(monkeypatch, exc=OSError("down"))
    s.put_session(sup.parse_session(dict(AUTHED)))
    server, call = _relay(s)
    try:
        assert call("GET", "/")[0] == 502
    finally:
        server.shutdown()


def test_relay_refuses_without_a_key_and_non_get_and_traversal(s, monkeypatch):
    up = _Upstream(monkeypatch)
    server, call = _relay(s)
    try:
        assert call("GET", "/")[0] == 404  # no session
        s.put_session(sup.parse_session(dict(GOOD)))
        assert call("GET", "/")[0] == 404  # session without a key
        s.put_session(sup.parse_session(dict(AUTHED)))
        for m in ("POST", "PUT", "DELETE"):
            assert call(m, "/state")[0] == 404
        assert call("GET", "/%2e%2e/api/settings")[0] == 404
        assert up.requests == []
        s.delete_session()
        assert call("GET", "/")[0] == 404
    finally:
        server.shutdown()
