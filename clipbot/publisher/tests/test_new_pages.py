"""Near misses, Report and Analytics pages."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from clipbot import db
from clipbot.models import Clip, ClipStatus
from clipbot.publisher import analytics, create_app

from .conftest import FakeUploader


@pytest.fixture
def client(cfg):
    cfg.thresholds.min_virality, cfg.thresholds.near_miss_min = 7, 6
    return TestClient(create_app(cfg, uploaders={"youtube": FakeUploader()}))


def add(cfg, score, *, status=ClipStatus.REJECTED, reason="Decent jump.", hours_ago=1,
        streamer="allowed_streamer", video=True, title="A near miss"):
    clip = Clip(streamer=streamer, status=status, virality_score=score, reason=reason, title=title,
                caption="cap 🎥 twitch.tv/allowed_streamer",
                created_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago))
    if video:
        path = cfg.edited_dir / f"{clip.id}.mp4"
        path.write_bytes(b"mp4")
        clip.edited_path = str(path)
    assert db.insert_clip(cfg.db_path, clip)
    return clip.id


def test_near_misses_listed_best_first_and_filtered(client, cfg):
    good = add(cfg, 6.5, hours_ago=1)
    ok = add(cfg, 6.0, hours_ago=2)
    add(cfg, 5.5, hours_ago=3)                                        # too low
    add(cfg, 6.5, hours_ago=4, reason="spoiler: cutscene")            # spoiler
    add(cfg, 6.5, hours_ago=5, video=False)                           # video gone
    add(cfg, 6.5, hours_ago=24 * 5)                                   # too old
    page = client.get("/near").text
    assert "Near misses (2)" in page
    assert page.index(f'clip-{good}') < page.index(f'clip-{ok}')


def test_rescue_moves_to_review_queue(client, cfg):
    cid = add(cfg, 6.5)
    r = client.post(f"/clips/{cid}/rescue", data={"title": "Better title", "caption": "c"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/near")
    clip = db.get_clip(cfg.db_path, cid)
    assert clip.status == ClipStatus.PENDING_REVIEW and clip.title == "Better title"
    assert "Near misses (0)" in client.get("/near").text
    assert f"clip-{cid}" in client.get("/").text


def test_rescue_only_works_on_rejected(client, cfg):
    cid = add(cfg, 8, status=ClipStatus.PENDING_REVIEW)
    assert client.post(f"/clips/{cid}/rescue").status_code == 409


def test_not_good_hides_it_and_teaches_taste(client, cfg):
    cid = add(cfg, 6.5)
    client.post(f"/clips/{cid}/reject", data={"note": "boring", "view": "near"})
    assert "Near misses (0)" in client.get("/near").text
    [(clip, note)] = db.get_decisions(cfg.db_path, "rejected", 5)
    assert clip.id == cid and note == "boring"


def test_report_counts(client, cfg):
    add(cfg, 7.5, status=ClipStatus.PENDING_REVIEW, hours_ago=1)
    add(cfg, 6.5, hours_ago=2)
    add(cfg, 3, reason="spoiler: ending", hours_ago=3)
    add(cfg, 6.5, hours_ago=30)                                       # outside 12h
    failed = Clip(streamer="allowed_streamer", status=ClipStatus.FAILED,
                  reason="HelixError: POST /clips failed: 403", created_at=datetime.now(timezone.utc) - timedelta(hours=4))
    db.insert_clip(cfg.db_path, failed)
    page = client.get("/report").text
    assert "<b>4</b><span>clips made" in page
    assert "<b>1</b><span>scored 7+" in page and "<b>1</b><span>near misses" in page
    assert "<b>1</b><span>spoilers" in page and "Twitch refused to clip" in page
    assert "<b>5</b><span>clips made" in client.get("/report?hours=48").text


def test_analytics_page_shows_stats_and_login_button(client, cfg, monkeypatch):
    ch = cfg.channels()[0]
    async def fake_stats(cfg_, posted, refresh=False):
        good = analytics.ChannelStats(ch, ok=True, title="My Channel", subscribers=1234, total_views=56789,
                                      video_count=2, videos=[analytics.Video(
                                          "abcdefghijk", "<b>Big</b> jump", datetime.now(timezone.utc).isoformat(),
                                          "public", views=1410, likes=16, score=7.0, streamer="allowed_streamer")])
        bad = analytics.ChannelStats(ch, ok=False, needs_login=True, problem="can't read stats yet")
        return [good, bad]
    monkeypatch.setattr(analytics, "channel_stats", fake_stats)
    page = client.get("/analytics").text
    assert "56.8K" in page and "1,410 views" in page and "1,234" in page
    assert "&lt;b&gt;Big&lt;/b&gt; jump" in page
    assert "Log in to show stats" in page


def test_video_id_parsing_and_clip_index():
    assert analytics.video_id("https://youtube.com/shorts/KFKII96z0r4") == "KFKII96z0r4"
    assert analytics.video_id("https://www.youtube.com/watch?v=KFKII96z0r4&t=1") == "KFKII96z0r4"
    assert analytics.video_id("nope") is None
    clip = Clip(streamer="s", platform_urls={"youtube:main": "https://youtube.com/shorts/KFKII96z0r4"})
    assert analytics.clip_index([clip]) == {"KFKII96z0r4": clip}
