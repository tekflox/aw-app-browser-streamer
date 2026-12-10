import pytest

from streamer_app import settings
from streamer_app.settings import SetupError

GOOD = {"page_url": "https://example.com/live"}


def test_defaults_and_validate_ok():
    cfg = settings.validate(GOOD)
    assert cfg["fps"] == 30 and cfg["resolution"] == "1280x720"
    assert cfg["stream_autostart"] is False
    assert cfg["ingest_url"].startswith("rtmps://")


def test_public_view_has_no_key_field():
    view = settings.public_view(settings.effective(GOOD))
    assert "stream_key" not in view and view["stream_key_secret"] == "youtube_stream_key"


@pytest.mark.parametrize(
    "patch, fragment",
    [
        ({"page_url": ""}, "page_url"),
        ({"page_url": "ftp://x"}, "page_url"),
        ({"ingest_url": "https://x"}, "ingest_url"),
        ({"stream_key_secret": "  "}, "stream_key_secret"),
        ({"resolution": "640x480"}, "resolution"),
        ({"fps": 0}, "fps"),
        ({"fps": 120}, "fps"),
        ({"bitrate_kbps": 10}, "bitrate_kbps"),
        ({"reload_interval_s": -1}, "reload_interval_s"),
        ({"reload_interval_s": True}, "reload_interval_s"),
        ({"audio_volume": 201}, "audio_volume"),
        ({"audio_volume": -1}, "audio_volume"),
        ({"audio_volume": "loud"}, "audio_volume"),
        ({"page_guard": "on"}, "page_guard"),
        ({"audio_enabled": "yes"}, "audio_enabled"),
    ],
)
def test_validate_rejects_and_names_the_fix(patch, fragment):
    # a blank string falls back to the default, so use whitespace for the secret name
    with pytest.raises(SetupError) as exc:
        settings.validate({**GOOD, **patch})
    assert fragment in str(exc.value)


def test_audio_defaults_and_mute_values_are_valid():
    cfg = settings.validate(GOOD)
    assert cfg["audio_enabled"] is True and cfg["audio_volume"] == 100
    assert settings.validate({**GOOD, "audio_volume": 0})["audio_volume"] == 0
    assert settings.validate({**GOOD, "audio_enabled": False})["audio_enabled"] is False
    assert settings.validate({**GOOD, "audio_volume": 200})["audio_volume"] == 200


def test_page_guard_default_and_heartbeat_with_workspace_host_placeholder():
    assert settings.validate(GOOD)["page_guard"] == "off"
    cfg = settings.validate({"page_url": "http://{workspace_host}:9432/", "page_guard": "heartbeat"})
    assert cfg["page_guard"] == "heartbeat"


@pytest.mark.parametrize("patch", [
    {"page_url": "http://example.com/"},
    {"page_guard": "off"},
    {"page_url": "https://example.com/#k"},
    {"page_url": "https://user:pw@example.com/"},
])
def test_page_auth_secret_requires_https_heartbeat_and_clean_url(patch):
    base = {"page_url": "https://example.com/b/", "page_guard": "heartbeat", "page_auth_secret": "k"}
    assert settings.validate(base)["page_auth_secret"] == "k"
    with pytest.raises(settings.SetupError):
        settings.validate({**base, **patch})


def test_page_auth_secret_empty_by_default_and_no_constraint():
    assert settings.validate({"page_url": "http://example.com/"})["page_auth_secret"] == ""


def test_page_auth_secret_accepts_a_query_but_not_a_fragment_or_credentials():
    cfg = {**GOOD, "page_url": "https://api.example.com/api/apps/the-aw-office/?source=live",
           "page_auth_secret": "office_key", "page_guard": "heartbeat"}
    assert settings.validate(cfg)["page_url"].endswith("?source=live")
    for bad in ("https://api.example.com/o/#x", "https://u:p@api.example.com/o/"):
        with pytest.raises(SetupError):
            settings.validate({**cfg, "page_url": bad})
