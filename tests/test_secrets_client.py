import json

import pytest

from streamer_app import secrets_client as sc
from streamer_app.settings import SetupError


def fake(responses):
    def _call(method, path, body=None):
        return responses[(method, path)]

    return _call


LIST = ("GET", "/api/apps/secrets/secrets")
READ = ("POST", "/api/apps/secrets/secrets/k/read")


def test_missing_secret(monkeypatch):
    monkeypatch.setattr(sc, "_call", fake({LIST: (200, {"secrets": []})}))
    with pytest.raises(SetupError, match="does not exist"):
        sc.fetch_stream_key("k")


def test_gated_secret_never_calls_read(monkeypatch):
    # READ is absent from the table: calling it would KeyError.
    monkeypatch.setattr(sc, "_call", fake({LIST: (200, {"secrets": [{"name": "k", "auto_approve": False}]})}))
    with pytest.raises(SetupError, match="approval-gated"):
        sc.fetch_stream_key("k")


def test_open_secret_is_read(monkeypatch):
    monkeypatch.setattr(
        sc, "_call", fake({LIST: (200, {"secrets": [{"name": "k", "auto_approve": True}]}), READ: (200, {"value": "v"})})
    )
    assert sc.fetch_stream_key("k") == "v"


def test_list_http_error_and_bad_read(monkeypatch):
    monkeypatch.setattr(sc, "_call", fake({LIST: (500, {})}))
    with pytest.raises(SetupError, match="HTTP 500"):
        sc.fetch_stream_key("k")
    monkeypatch.setattr(
        sc, "_call", fake({LIST: (200, {"secrets": [{"name": "k", "auto_approve": True}]}), READ: (200, {"status": "pending"})})
    )
    with pytest.raises(SetupError, match="could not read"):
        sc.fetch_stream_key("k")


def test_call_unreachable_and_http_error(monkeypatch):
    import urllib.error

    def url_err(*a, **k):
        raise urllib.error.URLError("x")

    monkeypatch.setattr(sc.urllib.request, "urlopen", url_err)
    with pytest.raises(SetupError, match="unreachable"):
        sc._call("GET", "/x")

    def http_err(*a, **k):
        raise urllib.error.HTTPError("u", 403, "m", {}, None)

    monkeypatch.setattr(sc.urllib.request, "urlopen", http_err)
    assert sc._call("GET", "/x") == (403, {})


def test_call_success_sends_api_key_and_body(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"a": 1}'

    def urlopen(req, timeout):
        seen["h"] = dict(req.header_items())
        seen["d"] = req.data
        seen["u"] = req.full_url
        return Resp()

    monkeypatch.setattr(sc.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("AW_WORKSPACE_API_KEY", "k123")
    monkeypatch.setenv("AW_LOCAL_API_URL", "http://h:1/")
    assert sc._call("POST", "/p", {"x": 1}) == (200, {"a": 1})
    assert seen["h"]["X-api-key"] == "k123" and json.loads(seen["d"]) == {"x": 1} and seen["u"] == "http://h:1/p"
