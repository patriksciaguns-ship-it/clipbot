"""Review page: one tab/page per YouTube channel, each showing only its own clips."""
from fastapi.testclient import TestClient

from clipbot import db
from clipbot.config import StreamerConfig, YouTubeChannel
from clipbot.models import Clip, ClipStatus
from clipbot.publisher import create_app


def setup(cfg, tmp_path):
    cfg.streamers.append(StreamerConfig("streamer_b", permission=True))
    cfg.youtube_channels = [
        YouTubeChannel("main", token_file=str(tmp_path / "m.json")),
        YouTubeChannel("channel2", token_file=str(tmp_path / "c2.json"), streamers=["streamer_b"],
                       title="Chat Went Crazy"),
    ]
    for f in ("m.json", "c2.json"):
        (tmp_path / f).write_text("{}")
    clips = {}
    for i, (streamer, title) in enumerate([("allowed_streamer", "MAIN CLIP"), ("streamer_b", "CH2 CLIP")]):
        video = cfg.edited_dir / f"{i}.mp4"
        video.write_bytes(b"mp4")
        clip = Clip(streamer=streamer, title=title, status=ClipStatus.PENDING_REVIEW,
                    virality_score=7, edited_path=str(video))
        db.insert_clip(cfg.db_path, clip)
        clips[title] = clip
    return TestClient(create_app(cfg, uploaders={"youtube": None})), clips


def test_channel_pages_only_show_their_own_clips(cfg, tmp_path):
    client, _ = setup(cfg, tmp_path)
    all_page = client.get("/").text
    assert "MAIN CLIP" in all_page and "CH2 CLIP" in all_page
    assert "All (2)" in all_page and "Chat Went Crazy (1)" in all_page and "main (1)" in all_page

    ch2 = client.get("/c/channel2").text
    assert "CH2 CLIP" in ch2 and "MAIN CLIP" not in ch2
    assert "ClipBot · Chat Went Crazy" in ch2
    main = client.get("/c/main").text
    assert "MAIN CLIP" in main and "CH2 CLIP" not in main


def test_unknown_channel_is_404(cfg, tmp_path):
    client, _ = setup(cfg, tmp_path)
    assert client.get("/c/nope").status_code == 404


def test_reject_returns_to_same_channel_page(cfg, tmp_path):
    client, clips = setup(cfg, tmp_path)
    r = client.post(f"/clips/{clips['CH2 CLIP'].id}/reject", data={"view": "channel2"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/c/channel2?")
    # a bogus view falls back to the All page instead of a broken link
    r = client.post(f"/clips/{clips['MAIN CLIP'].id}/save", data={"view": "../evil"}, follow_redirects=False)
    assert r.headers["location"].startswith("/?")
