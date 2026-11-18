"""Clips interrupted by a crash/restart get finished on the next start instead of being lost."""
from clipbot import db, detector
from clipbot.models import Clip, ClipStatus


class FakeHelix:
    async def wait_for_clip(self, twitch_id, timeout):
        return {"url": f"https://clips.twitch.tv/{twitch_id}"}


async def test_resume_downloads_stuck_clip_and_fails_uncreated_one(cfg, monkeypatch):
    async def fake_download(url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"mp4")
        return dest

    monkeypatch.setattr(detector, "download_clip", fake_download)
    stuck = Clip(streamer="allowed_streamer", twitch_clip_id="SomeClip-abc")
    never_made = Clip(streamer="other_streamer")
    db.insert_clip(cfg.db_path, stuck)
    db.insert_clip(cfg.db_path, never_made)

    await detector.resume_unfinished(cfg, FakeHelix())

    done = db.get_clip(cfg.db_path, stuck.id)
    assert done.status is ClipStatus.DOWNLOADED
    assert done.source_url == "https://clips.twitch.tv/SomeClip-abc"
    assert db.get_clip(cfg.db_path, never_made.id).status is ClipStatus.FAILED
