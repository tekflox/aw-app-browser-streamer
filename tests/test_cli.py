import io
import json
import sys
import urllib.error

import pytest

sys.path.insert(0, __file__.rsplit("/tests/", 1)[0])
from commands import browser_streamer as cli  # noqa: E402

ST = {"state": "retrying", "desired": "running", "autostart": True, "attempt": 3,
      "next_retry_at": 5, "last_error": "boom", "settings": {"page_url": "https://e.com", "fps": 30}}


def patch_call(monkeypatch, code=200, body=ST):
    calls = []
    monkeypatch.setattr(cli, "_call", lambda m, p: calls.append((m, p)) or (code, body))
    return calls


def test_status_text_and_json(monkeypatch, capsys):
    calls = patch_call(monkeypatch)
    assert cli.run(["status"]) == 0
    out = capsys.readouterr().out
    assert "retrying" in out and "attempt:    3" in out and "last error: boom" in out and "autostart:  on" in out
    assert cli.run(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "retrying"
    assert calls[0] == ("GET", "/status")


def test_start_stop_use_post(monkeypatch):
    calls = patch_call(monkeypatch)
    cli.run(["start"])
    cli.run(["stop"])
    assert calls == [("POST", "/start"), ("POST", "/stop")]


def test_help_and_unknown(capsys):
    assert cli.run([]) == 0 and "browser-streamer" in capsys.readouterr().out
    assert cli.run(["frobnicate"]) == 2


def test_error_response_and_unreachable(monkeypatch, capsys):
    patch_call(monkeypatch, 400, {"detail": "page_url is missing"})
    assert cli.run(["start"]) == 1
    assert "page_url is missing" in capsys.readouterr().err
    patch_call(monkeypatch, 500, {})
    assert cli.run(["start"]) == 1
    monkeypatch.setattr(cli, "_call", lambda m, p: (_ for _ in ()).throw(urllib.error.URLError("x")))
    assert cli.run(["status"]) == 1


def test_call_builds_request(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"x": 1}'

    def urlopen(req, timeout):
        seen.update(url=req.full_url, method=req.method, headers=dict(req.header_items()), data=req.data)
        return Resp()

    monkeypatch.setattr(cli.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("AW_WORKSPACE_API_KEY", "kk")
    monkeypatch.setenv("AW_LOCAL_API_URL", "http://h:9/")
    assert cli._call("POST", "/start") == (200, {"x": 1})
    assert seen["url"] == "http://h:9/api/apps/browser-streamer/start" and seen["data"] == b""
    assert seen["headers"]["X-api-key"] == "kk"


def test_call_http_error_body(monkeypatch):
    def urlopen(req, timeout):
        raise urllib.error.HTTPError("u", 400, "m", {}, io.BytesIO(b'{"detail": "d"}'))

    monkeypatch.setattr(cli.urllib.request, "urlopen", urlopen)
    assert cli._call("GET", "/x") == (400, {"detail": "d"})

    def urlopen2(req, timeout):
        raise urllib.error.HTTPError("u", 502, "m", {}, io.BytesIO(b"<html>"))

    monkeypatch.setattr(cli.urllib.request, "urlopen", urlopen2)
    assert cli._call("GET", "/x") == (502, {})


def test_env_file_and_base(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("AW_WORKSPACE_API_KEY=fromfile\nAW_WORKSPACE_API_URL=http://f:1\n")
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path))
    monkeypatch.delenv("AW_LOCAL_API_URL", raising=False)
    monkeypatch.delenv("AW_WORKSPACE_API_URL", raising=False)
    assert cli._env_file_value("AW_WORKSPACE_API_KEY") == "fromfile"
    assert cli._base() == "http://f:1"
    assert cli._env_file_value("NOPE") is None
    monkeypatch.setenv("AW_WORKSPACE_HOME", str(tmp_path / "missing"))
    assert cli._env_file_value("AW_WORKSPACE_API_KEY") is None
    assert cli._base().startswith("http://127.0.0.1:")
