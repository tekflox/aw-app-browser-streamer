import asyncio
import json

import pytest

from streamer_app import controller as ctl
from streamer_app.settings import SetupError

CFG = {"page_url": "https://example.com/live", "stream_autostart": False}
KEY = "super-secret-key-123"


class FakeContainers:
    def __init__(self, running=True):
        self.running = running
        self.calls = []
        self.broken = False

    def status(self):
        if self.broken:
            raise RuntimeError("no engine")
        return {"running": self.running, "url": "http://fake:8080"}

    def start(self):
        self.calls.append("start")
        self.running = True

    def stop(self):
        self.calls.append("stop")
        self.running = False


class FakeApi:
    def __init__(self):
        self.snap = {"state": "idle", "session": None, "attempt": 0}
        self.puts = []
        self.deleted = 0
        self.health = {"ok": True, "api_version": 5}
        self.down = False

    def healthz(self):
        if self.down:
            raise ConnectionError("down")
        return self.health

    def status(self):
        if self.down:
            raise ConnectionError("down")
        return self.snap

    def put_session(self, body):
        self.puts.append(body)
        self.snap = {"state": "sending", "session": {**{k: v for k, v in body.items() if k not in ("stream_key", "page_auth_key", "page_auth_secret")}, "page_auth_secret": body.get("page_auth_secret", "")}, "attempt": 0}

    def delete_session(self):
        self.deleted += 1
        self.snap = {"state": "idle", "session": None}


@pytest.fixture
def env(tmp_path):
    containers = FakeContainers()
    api = FakeApi()
    config = dict(CFG)
    keys = []

    def fetch(name):
        keys.append(name)
        return KEY

    c = ctl.Controller(
        data_dir=str(tmp_path),
        get_config=lambda: config,
        containers=containers,
        fetch_key=fetch,
        api_factory=lambda url: api,
    )
    return c, containers, api, config, keys


def run(coro):
    return asyncio.run(coro)


def test_default_is_stopped_and_status_stopped(env):
    c, *_ = env
    assert c.desired() == "stopped"
    st = run(c.status())
    assert st["state"] == "stopped" and st["autostart"] is False
    assert "\"stream_key\"" not in json.dumps(st)


def test_start_validates_then_reconcile_puts_session_with_key(env):
    c, containers, api, config, keys = env
    run(c.start())
    assert c.desired() == "running"
    run(c.reconcile())
    assert len(api.puts) == 1 and api.puts[0]["stream_key"] == KEY
    assert keys == ["youtube_stream_key"]
    st = run(c.status())
    assert st["state"] == "sending"
    assert KEY not in json.dumps(st)
    run(c.reconcile())  # in sync: no second key read, no second put
    assert len(api.puts) == 1 and len(keys) == 1


def test_start_rejects_bad_config(env):
    c, _, _, config, _ = env
    config["page_url"] = ""
    with pytest.raises(SetupError):
        run(c.start())
    assert c.desired() == "stopped"


def test_reconcile_starts_missing_container_and_reputs_when_idle(env):
    c, containers, api, *_ = env
    containers.running = False
    run(c.start())
    run(c.reconcile())
    assert "start" in containers.calls
    api.snap = {"state": "idle", "session": None}  # engine restarted the container
    run(c.reconcile())
    assert len(api.puts) == 2


def test_config_change_reputs_session(env):
    c, _, api, config, _ = env
    run(c.start())
    run(c.reconcile())
    config["reload_interval_s"] = 30
    run(c.reconcile())
    assert api.puts[-1]["reload_interval_s"] == 30


def test_secret_errors_become_setup_error_and_do_not_retry_loop(env):
    c, _, api, _, _ = env

    def boom(name):
        raise SetupError(f"secret '{name}' is approval-gated")

    c.fetch_key = boom
    run(c.start())
    run(c.reconcile())
    st = run(c.status())
    assert st["state"] == "setup_error" and "approval-gated" in st["last_error"]
    assert api.puts == []


def test_api_version_mismatch(env):
    c, _, api, *_ = env
    api.health = {"ok": True, "api_version": 99}
    run(c.start())
    run(c.reconcile())
    assert "api_version" in run(c.status())["last_error"]


def test_engine_unavailable(env):
    c, containers, *_ = env
    run(c.start())
    containers.broken = True
    run(c.reconcile())
    st = run(c.status())
    assert st["state"] == "setup_error" and "engine unavailable" in st["last_error"]


def test_container_not_answering_reports_starting(env):
    c, _, api, *_ = env
    run(c.start())
    api.down = True
    run(c.reconcile())
    assert run(c.status())["state"] == "starting"
    assert c.setup_error is None


def test_status_when_container_not_running(env):
    c, containers, *_ = env
    containers.running = False
    c.set_desired("running")
    assert run(c.status())["state"] == "starting"


def test_stop_orders_desired_first_then_delete_then_container_stop(env):
    c, containers, api, *_ = env
    run(c.start())
    run(c.reconcile())
    st = run(c.stop())
    assert st["state"] == "stopped" and api.deleted == 1 and containers.calls[-1] == "stop"
    run(c.reconcile())  # a late reconcile must not resurrect it
    assert len(api.puts) == 1 and containers.running is False


def test_reconcile_stopped_stops_a_running_container(env):
    c, containers, *_ = env
    run(c.reconcile())
    assert containers.calls == ["stop"]


def test_activate_autostart_on_sets_running(env):
    c, _, _, config, _ = env
    config["stream_autostart"] = True
    run(c.activate())
    assert c.desired() == "running"


def test_activate_off_keeps_live_stream_else_stops(env):
    c, _, api, *_ = env
    c.set_desired("running")
    api.snap = {"state": "sending"}
    run(c.activate())
    assert c.desired() == "running"
    api.snap = {"state": "idle"}
    run(c.activate())
    assert c.desired() == "stopped"


def test_activate_off_container_not_running_stops(env):
    c, containers, *_ = env
    c.set_desired("running")
    containers.running = False
    run(c.activate())
    assert c.desired() == "stopped"


def test_activate_off_unreachable_stops(env):
    c, _, api, *_ = env
    c.set_desired("running")
    api.down = True
    run(c.activate())
    assert c.desired() == "stopped"


def test_corrupt_desired_file_reads_stopped(env, tmp_path):
    c, *_ = env
    (tmp_path / "desired.json").write_text("{nope")
    assert c.desired() == "stopped"
    (tmp_path / "desired.json").write_text('{"desired": "weird"}')
    assert c.desired() == "stopped"


def test_stop_tolerates_dead_engine(env):
    c, containers, *_ = env
    containers.broken = True
    st = run(c.stop())
    assert st["state"] == "stopped"


def test_container_api_error_paths(monkeypatch):
    import urllib.error

    api = ctl.ContainerApi("http://x:1/")

    def http_err(*a, **k):
        raise urllib.error.HTTPError("u", 500, "m", {}, None)

    monkeypatch.setattr(ctl.urllib.request, "urlopen", http_err)
    with pytest.raises(ConnectionError) as exc:
        api.status()
    assert "500" in str(exc.value)

    def url_err(*a, **k):
        raise urllib.error.URLError("nope")

    monkeypatch.setattr(ctl.urllib.request, "urlopen", url_err)
    with pytest.raises(ConnectionError):
        api.healthz()


def test_container_api_success(monkeypatch):
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true}'

    seen = []
    monkeypatch.setattr(ctl.urllib.request, "urlopen", lambda req, timeout: seen.append((req.method, req.full_url)) or Resp())
    api = ctl.ContainerApi("http://x:1")
    assert api.healthz() == {"ok": True}
    api.put_session({"a": 1})
    api.delete_session()
    assert [m for m, _ in seen] == ["GET", "PUT", "DELETE"]


def test_setup_error_is_shared_between_workers(env, tmp_path):
    c, *_ = env
    c.set_desired("running")
    c.setup_error = "secret 'k' does not exist"
    other = ctl.Controller(
        data_dir=str(tmp_path),
        get_config=lambda: dict(CFG),
        containers=FakeContainers(),
        fetch_key=lambda n: KEY,
        api_factory=lambda url: FakeApi(),
    )
    st = run(other.status())
    assert st["state"] == "setup_error" and "does not exist" in st["last_error"]
    c.setup_error = None
    c.setup_error = None  # clearing twice is fine
    assert other.setup_error is None
    (tmp_path / "setup_error.json").write_text("{bad")
    assert other.setup_error is None


def test_audio_settings_reach_the_session_and_a_change_reputs(env):
    c, _, api, config, keys = env
    run(c.start())
    run(c.reconcile())
    assert api.puts[0]["audio_enabled"] is True and api.puts[0]["audio_volume"] == 100
    config["audio_volume"] = 40
    config["audio_enabled"] = False
    run(c.reconcile())
    assert len(api.puts) == 2
    assert api.puts[1]["audio_volume"] == 40 and api.puts[1]["audio_enabled"] is False


# ---- page_auth_secret

AUTH_CFG = {"page_url": "https://api.example.com/api/apps/office/broadcast/", "page_guard": "heartbeat",
            "page_auth_secret": "office_key"}
PAGE_KEY = "page-secret-key-789"


def _auth_env(tmp_path, fetch):
    containers, api, config = FakeContainers(), FakeApi(), {**CFG, **AUTH_CFG}
    c = ctl.Controller(data_dir=str(tmp_path), get_config=lambda: config, containers=containers,
                       fetch_key=fetch, api_factory=lambda url: api)
    return c, api, config


def test_page_auth_secret_is_read_and_put_but_never_reported(tmp_path):
    names = []

    def fetch(name):
        names.append(name)
        return PAGE_KEY if name == "office_key" else KEY

    c, api, _ = _auth_env(tmp_path, fetch)
    run(c.start())
    run(c.reconcile())
    assert names == ["youtube_stream_key", "office_key"]
    assert api.puts[0]["page_auth_key"] == PAGE_KEY and api.puts[0]["stream_key"] == KEY
    st = run(c.status())
    assert st["state"] == "sending" and PAGE_KEY not in json.dumps(st) and KEY not in json.dumps(st)
    run(c.reconcile())  # in sync: no second read or put
    assert len(api.puts) == 1 and len(names) == 2


def test_page_auth_not_set_sends_no_key_field(env):
    c, _, api, *_ = env
    run(c.start())
    run(c.reconcile())
    assert "page_auth_key" not in api.puts[0]


def test_page_auth_secret_read_failure_starts_nothing(tmp_path):
    def fetch(name):
        if name == "office_key":
            raise SetupError("secret 'office_key' does not exist: add it in Apps, Secrets")
        return KEY

    c, api, _ = _auth_env(tmp_path, fetch)
    run(c.start())
    run(c.reconcile())
    assert api.puts == []
    st = run(c.status())
    assert st["state"] == "setup_error" and "office_key" in st["last_error"]


def test_page_auth_secret_added_later_reputs_session(env):
    c, _, api, config, _ = env
    run(c.start())
    run(c.reconcile())
    config.update(AUTH_CFG)
    run(c.reconcile())
    assert len(api.puts) == 2 and api.puts[-1]["page_auth_key"] == KEY


def test_renaming_the_page_auth_secret_refetches_and_reputs(tmp_path):
    keys = {"office_key": "old-page-key", "new_office_key": "new-page-key"}
    c, api, config = _auth_env(tmp_path, lambda n: keys.get(n, KEY))
    run(c.start())
    run(c.reconcile())
    config["page_auth_secret"] = "new_office_key"
    run(c.reconcile())
    assert len(api.puts) == 2 and api.puts[-1]["page_auth_key"] == "new-page-key"


def test_credential_lookup_failure_stops_the_live_session_and_recovers(tmp_path):
    available = {"office_key"}

    def fetch(name):
        if name in ("office_key", "missing_key") and name not in available:
            raise SetupError(f"secret '{name}' does not exist")
        return KEY

    c, api, config = _auth_env(tmp_path, fetch)
    run(c.start())
    run(c.reconcile())
    assert api.snap["state"] == "sending"
    config.update(page_url="https://api.example.com/other/", page_auth_secret="missing_key")
    run(c.reconcile())
    assert api.deleted == 1 and api.snap["session"] is None
    assert run(c.status())["state"] == "setup_error" and c.desired() == "running"
    available.add("missing_key")  # the secret appears: reconcile recovers by itself
    run(c.reconcile())
    assert api.snap["state"] == "sending" and api.puts[-1]["page_auth_key"] == KEY
