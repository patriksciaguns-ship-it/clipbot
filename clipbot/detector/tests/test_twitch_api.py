"""Helix client + live trigger handling, fully offline via httpx.MockTransport."""
from pathlib import Path

import httpx
import pytest

import clipbot.detector as detector
from clipbot import db
from clipbot.config import Secrets
from clipbot.detector.spike import Trigger
from clipbot.detector.twitch_api import Helix, HelixError
from clipbot.models import ClipStatus

SECRETS = Secrets(twitch_client_id="cid", twitch_client_secret="secret",
                  twitch_user_token="old", twitch_refresh_token="refresh")


class FakeSleep:
    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)


def make_helix(handler):
    sleep = FakeSleep()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Helix(SECRETS, client=client, sleep=sleep), sleep


async def test_401_refreshes_token_and_retries():
    seen_tokens = []

    def handler(req: httpx.Request):
        if req.url.host == "id.twitch.tv":
            assert b"grant_type=refresh_token" in req.content
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "refresh2"})
        seen_tokens.append(req.headers["Authorization"])
        if req.headers["Authorization"] == "Bearer old":
            return httpx.Response(401, json={"message": "Invalid OAuth token"})
        return httpx.Response(200, json={"data": [{"id": "123"}]})

    helix, _ = make_helix(handler)
    assert await helix.get_user_id("Someone") == "123"
    assert seen_tokens == ["Bearer old", "Bearer new"]
    assert helix.token == "new" and helix.refresh_token == "refresh2"


async def test_401_twice_raises():
    def handler(req):
        if req.url.host == "id.twitch.tv":
            return httpx.Response(200, json={"access_token": "new"})
        return httpx.Response(401)

    helix, _ = make_helix(handler)
    with pytest.raises(HelixError):
        await helix.get_stream("1")


async def test_429_waits_then_retries():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Ratelimit-Reset": "not-a-number"})
        return httpx.Response(200, json={"data": [{"id": "abc"}]})

    helix, sleep = make_helix(handler)
    assert await helix.create_clip("1") == "abc"
    assert sleep.calls == [2.0]


async def test_429_forever_gives_up():
    helix, sleep = make_helix(lambda req: httpx.Response(429))
    with pytest.raises(HelixError):
        await helix.get_clip("x")
    assert len(sleep.calls) == 3


async def test_user_id_is_cached():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(200, json={"data": [{"id": "9"}]})

    helix, _ = make_helix(handler)
    await helix.get_user_id("a")
    await helix.get_user_id("A")
    assert calls["n"] == 1


# ---------- handle_trigger (the live-mode path) ----------

def trigger(ts=1_700_000_000.0):
    return Trigger(channel="allowed_streamer", ts=ts, zscore=5.5, count=40,
                   unique_chatters=30, hype_ratio=0.9, chat_sample=[f"u{i}: KEKW" for i in range(30)])


def twitch_handler(live=True, clip_ready=True):
    def handler(req: httpx.Request):
        path = req.url.path
        if path.endswith("/users"):
            return httpx.Response(200, json={"data": [{"id": "42"}]})
        if path.endswith("/streams"):
            return httpx.Response(200, json={"data": [{"viewer_count": 1000}] if live else []})
        if path.endswith("/clips") and req.method == "POST":
            return httpx.Response(202, json={"data": [{"id": "ClipABC", "edit_url": "x"}]})
        if path.endswith("/clips"):
            data = [{"id": "ClipABC", "url": "https://clips.twitch.tv/ClipABC"}] if clip_ready else []
            return httpx.Response(200, json={"data": data})
        return httpx.Response(404)
    return handler


async def test_offline_stream_is_skipped(cfg):
    helix, _ = make_helix(twitch_handler(live=False))
    await detector.handle_trigger(cfg, helix, trigger())
    assert db.get_by_status(cfg.db_path, ClipStatus.DETECTED) == []
    assert db.get_by_status(cfg.db_path, ClipStatus.FAILED) == []


async def test_live_happy_path(cfg, monkeypatch):
    async def fake_download(url, dest: Path):
        dest.write_bytes(b"mp4")
        return dest

    monkeypatch.setattr(detector, "download_clip", fake_download)
    helix, _ = make_helix(twitch_handler())
    await detector.handle_trigger(cfg, helix, trigger())

    [clip] = db.get_by_status(cfg.db_path, ClipStatus.DOWNLOADED)
    assert clip.twitch_clip_id == "ClipABC"
    assert clip.source_url == "https://clips.twitch.tv/ClipABC"
    assert Path(clip.raw_path).exists()
    assert clip.spike_score == 5.5 and len(clip.chat_sample) == 30


async def test_clip_never_appears_marks_failed(cfg):
    helix, _ = make_helix(twitch_handler(clip_ready=False))
    await detector.handle_trigger(cfg, helix, trigger())
    [clip] = db.get_by_status(cfg.db_path, ClipStatus.FAILED)
    assert "never appeared" in clip.reason


async def test_download_failure_marks_failed(cfg, monkeypatch):
    async def broken_download(url, dest):
        raise detector.downloader.DownloadError("yt-dlp exit 1")

    monkeypatch.setattr(detector, "download_clip", broken_download)
    helix, _ = make_helix(twitch_handler())
    await detector.handle_trigger(cfg, helix, trigger())
    [clip] = db.get_by_status(cfg.db_path, ClipStatus.FAILED)
    assert "yt-dlp" in clip.reason


async def test_no_permission_streamer_never_hits_twitch(cfg):
    def handler(req):
        raise AssertionError("should not call Twitch")

    helix, _ = make_helix(handler)
    trig = trigger()
    trig.channel = "no_permission"
    await detector.handle_trigger(cfg, helix, trig)
