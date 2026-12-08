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
    ],
)
def test_validate_rejects_and_names_the_fix(patch, fragment):
    # a blank string falls back to the default, so use whitespace for the secret name
    with pytest.raises(SetupError) as exc:
        settings.validate({**GOOD, **patch})
    assert fragment in str(exc.value)
