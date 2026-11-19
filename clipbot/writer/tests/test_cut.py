"""Claude picks the best part of the clip; the writer trims the video to it."""
import shutil
from pathlib import Path

import pytest

import clipbot.writer as writer
from clipbot import db
from clipbot.models import Clip, ClipStatus
from clipbot.writer import cut, frames
from clipbot.writer.parse import parse_reply
from clipbot.writer.tests.test_writer import STREAMER, fake, reply  # noqa: F401  (fixture reuse)

SAMPLE = Path(__file__).resolve().parents[3] / "fixtures" / "sample_stream.mp4"
HAS_FFMPEG = bool(frames._bin("ffmpeg") and frames._bin("ffprobe"))


def test_plan_cut_clamps_and_refuses_silly_cuts():
    assert cut.plan_cut(30, 14, 28) == (14, 28)
    assert cut.plan_cut(30, -3, 50) is None          # clamps to the whole clip = nothing to cut
    assert cut.plan_cut(30, 25, 29) is None          # under 10s left: keep the whole clip
    assert cut.plan_cut(30, 12, 99) == (12, 30)      # end past the clip is clamped
    assert cut.plan_cut(30, 0.5, 29.5) is None       # saves under 1.5s: not worth re-encoding


def test_parse_reads_the_cut_and_rejects_a_backwards_one():
    ok, _ = parse_reply(reply(cut_start=12, cut_end=28), STREAMER)
    assert ok["cut"] == (12.0, 28.0)
    none, _ = parse_reply(reply(), STREAMER)
    assert none["cut"] is None                        # no frames -> no cut, still valid
    bad, errors = parse_reply(reply(cut_start=20, cut_end=5), STREAMER)
    assert bad is None and "cut_start" in errors[0]


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
async def test_apply_cut_really_trims_the_video(tmp_path):
    video = tmp_path / "clip.mp4"
    shutil.copy(SAMPLE, video)
    full = await frames.probe_duration(str(video))
    assert full > 13
    assert await cut.apply_cut(str(video), 1.0, 12.0)
    assert abs(await frames.probe_duration(str(video)) - 11.0) < 0.3
    assert not (tmp_path / "clip.cut.mp4").exists()


async def test_broken_video_keeps_the_clip_instead_of_failing(tmp_path):
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"not a video")
    assert await cut.apply_cut(str(video), 5, 20) is False
    assert video.read_bytes() == b"not a video"


@pytest.mark.parametrize("score, spoiler, expect_cut", [(8, False, True), (2, False, False), (8, True, False)])
async def test_only_clips_that_will_be_kept_get_cut(cfg, fake, monkeypatch, score, spoiler, expect_cut):
    fake(reply(virality_score=score, spoiler=spoiler, cut_start=10, cut_end=25))
    calls = []

    async def fake_cut(path, start, end):
        calls.append((path, start, end))
        return True

    async def no_frames(path):
        return []

    monkeypatch.setattr(writer.cutter, "apply_cut", fake_cut)
    monkeypatch.setattr(writer.frame_grabber, "extract_frames", no_frames)
    clip = Clip(streamer=STREAMER, transcript="huge crash", status=ClipStatus.EDITED, edited_path="/x/c.mp4")
    db.insert_clip(cfg.db_path, clip)
    await writer.write_clip(clip.id, cfg)
    assert calls == ([("/x/c.mp4", 10.0, 25.0)] if expect_cut else [])
