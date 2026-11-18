import pytest

from clipbot.models import Clip
from clipbot.publisher import youtube
from clipbot.publisher.errors import PermanentUploadError


def test_title_gets_shorts_tag():
    assert youtube.build_title(Clip(streamer="s", title="Big play")) == "Big play #Shorts"


def test_long_title_no_tag_and_no_angle_brackets():
    title = youtube.build_title(Clip(streamer="s", title="<b>" + "x" * 120))
    assert len(title) <= 100 and "#Shorts" not in title and "<" not in title


def test_body():
    body = youtube.build_body(Clip(streamer="s", title="t", caption="cap", hashtags=["gaming", "#clutch"]))
    assert body["snippet"]["description"] == "cap\n\n#gaming #clutch"
    assert body["snippet"]["tags"] == ["gaming", "clutch"]
    assert body["snippet"]["categoryId"] == "20"
    assert body["status"]["privacyStatus"] == youtube.DEFAULT_PRIVACY


async def test_upload_without_token_is_permanent_error(cfg, tmp_path):
    cfg.secrets.youtube_token_file = str(tmp_path / "missing.json")
    with pytest.raises(PermanentUploadError, match="--auth"):
        await youtube.upload(Clip(streamer="s", edited_path=str(tmp_path / "a.mp4")), cfg)


async def test_upload_returns_shorts_url(cfg, monkeypatch):
    monkeypatch.setattr(youtube, "_upload_sync", lambda path, body, cfg: "abc123")
    assert await youtube.upload(Clip(streamer="s"), cfg) == "https://youtube.com/shorts/abc123"
