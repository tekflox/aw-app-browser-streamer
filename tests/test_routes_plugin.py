import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from streamer_app import plugin as plugin_mod
from streamer_app import routes
from streamer_app.settings import SetupError


class FakeCtl:
    async def status(self):
        return {"state": "stopped"}

    async def start(self):
        raise SetupError("page_url is missing")

    async def stop(self):
        return {"state": "stopped"}


def test_routes_happy_and_setup_error():
    client = TestClient(routes.build_routes(lambda: FakeCtl()))
    assert client.get("/status").json() == {"state": "stopped"}
    assert client.post("/stop").json() == {"state": "stopped"}
    r = client.post("/start")
    assert r.status_code == 400 and "page_url" in r.json()["detail"]


def test_routes_503_before_activation():
    client = TestClient(routes.build_routes(lambda: None))
    assert client.get("/status").status_code == 503


class Facade:
    def __init__(self, fail=None):
        self.registered = []
        self.fail = fail

    def register(self, *a, **k):
        if self.fail:
            raise self.fail
        self.registered.append((a, k))

    def mounted(self, app):
        self.registered.append(app)


class Ctx:
    app_id = "browser-streamer"
    version = "1.2.3"
    provision = True

    def __init__(self, pkg, fail=None):
        self.package_dir = str(pkg)
        self.config = {"page_url": "https://e.com", "stream_autostart": True}
        self.containers = Facade(fail)
        self.watchdog = Facade()
        self.routes = Facade()
        self.status = lambda: {}


def pkg(tmp_path):
    (tmp_path / "aw-app.json").write_text(
        json.dumps({"runtime": {"resources": {"cpus": 4.0, "mem_mb": 4096}, "run_flags_needed": ["--shm-size=1g"]}})
    )
    return tmp_path


def test_activate_registers_container_tick_and_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    ctx = Ctx(pkg(tmp_path))
    p = plugin_mod.BrowserStreamerPlugin()
    asyncio.run(p.activate(ctx))
    (args, kwargs), = ctx.containers.registered
    assert args == ("ghcr.io/tekflox/aw-app-browser-streamer:v1.2.3", 8080)
    assert kwargs["run_flags"] == ["--shm-size=1g"] and kwargs["autostart"] is False
    assert ctx.watchdog.registered[0][0][0] == "reconcile"
    assert p.controller.desired() == "running"  # autostart on, provisioning worker
    asyncio.run(p.deactivate())


def test_activate_non_provisioning_worker_does_not_touch_desired(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    ctx = Ctx(pkg(tmp_path))
    ctx.provision = False
    p = plugin_mod.BrowserStreamerPlugin()
    asyncio.run(p.activate(ctx))
    assert p.controller.desired() == "stopped"


def test_activate_tolerates_already_registered_but_not_other_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    asyncio.run(plugin_mod.BrowserStreamerPlugin().activate(Ctx(pkg(tmp_path), RuntimeError("container already registered"))))
    with pytest.raises(RuntimeError):
        asyncio.run(plugin_mod.BrowserStreamerPlugin().activate(Ctx(pkg(tmp_path), RuntimeError("boom"))))


def test_on_config_saved_reconciles(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "home"))
    p = plugin_mod.BrowserStreamerPlugin()
    asyncio.run(p.on_config_saved(None))  # before activate: no-op
    asyncio.run(p.activate(Ctx(pkg(tmp_path))))
    called = []

    async def fake():
        called.append(1)

    p.controller.reconcile = fake
    asyncio.run(p.on_config_saved(None))
    assert called == [1]


def test_data_dir_default(monkeypatch):
    monkeypatch.delenv("AW_WORKSPACE_HOME", raising=False)
    monkeypatch.setenv("AW_WORKSPACE_CONTAINER_DIR", "/w")
    assert plugin_mod._data_dir("x") == "/w/.aw-workspace/data/x"
