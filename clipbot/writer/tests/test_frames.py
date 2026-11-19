"""Claude gets still frames from the clip so it can judge visual moments."""
import base64
from pathlib import Path

import pytest

import clipbot.writer as writer
from clipbot import db
from clipbot.models import Clip, ClipStatus
from clipbot.writer import frames
from clipbot.writer.prompt import build_user_content
from clipbot.writer.tests.test_writer import STREAMER, fake, reply  # noqa: F401  (fixture reuse)

SAMPLE = Path(__file__).resolve().parents[3] / "fixtures" / "sample_stream.mp4"
HAS_FFMPEG = bool(frames._bin("ffmpeg") and frames._bin("ffprobe"))


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
async def test_extracts_timestamped_real_jpeg_frames():
    duration = await frames.probe_duration(str(SAMPLE))
    got = await frames.extract_frames(str(SAMPLE))
    assert len(got) >= int(duration / frames.EVERY_SECONDS) - 1
    times = [t for t, _ in got]
    assert times == sorted(times) and times[-1] < duration
    assert all(base64.b64decode(f)[:3] == b"\xff\xd8\xff" for _, f in got)  # JPEG magic bytes


async def test_missing_video_gives_no_frames_instead_of_crashing(tmp_path):
    assert await frames.extract_frames(str(tmp_path / "nope.mp4")) == []
    assert await frames.extract_frames(None) == []


def test_user_content_with_and_without_frames():
    clip = Clip(streamer=STREAMER, transcript="no way")
    assert isinstance(build_user_content(clip, []), str)
    blocks = build_user_content(clip, [(1.0, "AAAA"), (3.0, "BBBB")])
    assert [b["type"] for b in blocks] == ["text", "text", "image", "text", "image", "text"]
    assert blocks[1]["text"] == "t=1.0s"
    assert blocks[2]["source"]["media_type"] == "image/jpeg"


async def test_claude_receives_the_frames(cfg, fake, monkeypatch):
    client = fake(reply())

    async def two_frames(path):
        return [(1.0, "AAAA"), (3.0, "BBBB")]

    monkeypatch.setattr(writer.frame_grabber, "extract_frames", two_frames)
    clip = Clip(streamer=STREAMER, transcript="huge crash", status=ClipStatus.EDITED)
    db.insert_clip(cfg.db_path, clip)
    assert await writer.write_clip(clip.id, cfg) == ClipStatus.WRITTEN
    first = client.calls[0]["messages"][0]["content"]
    assert sum(1 for b in first if b["type"] == "image") == 2


async def test_offline_mode_never_grabs_frames(cfg, monkeypatch):
    async def boom(path):
        raise AssertionError("offline mode must not extract frames")

    monkeypatch.setattr(writer.frame_grabber, "extract_frames", boom)
    clip = Clip(streamer=STREAMER, transcript="huge crash", status=ClipStatus.EDITED)
    db.insert_clip(cfg.db_path, clip)
    assert await writer.write_clip(clip.id, cfg, offline=True) == ClipStatus.WRITTEN
