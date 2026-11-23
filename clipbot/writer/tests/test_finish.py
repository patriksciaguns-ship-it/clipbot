"""Finish: trim + hook title + punch-in zoom in one re-encode."""
import shutil
from pathlib import Path

import pytest

from clipbot.writer import cut, finish, frames

SAMPLE = Path(__file__).resolve().parents[3] / "fixtures" / "sample_stream.mp4"
HAS_FFMPEG = bool(frames._bin("ffmpeg") and frames._bin("ffprobe"))


def test_hook_text_drops_emoji_hashtag_and_ass_tags():
    assert finish.hook_text("He did WHAT 💀😭 #Shorts") == "He did WHAT"
    assert finish.hook_text("a {\\b1}trick{\\b0}") == "a (/b1)trick(/b0)"
    assert finish.build_hook_ass("💀") is None


def test_hook_ass_shows_title_for_the_first_seconds():
    ass = finish.build_hook_ass("He jumped the bridge", 2.8)
    line = [l for l in ass.splitlines() if l.startswith("Dialogue:")][0]
    assert line.startswith("Dialogue: 0,0:00:00.00,0:00:02.80,Hook") and line.endswith("He jumped the bridge")


def test_zoom_expression_peaks_at_the_moment():
    expr = finish.zoom_expr(5.0, fps=30)
    def at(t):
        e = expr.replace("in/30", str(t * 30) + "/30")
        return eval(e.replace("clip(", "_clip("), {"_clip": lambda x, lo, hi: max(lo, min(hi, x))})
    assert at(0) == 1 and at(4.8) == 1
    assert at(5.3) == pytest.approx(1 + finish.ZOOM)
    assert at(10) == 1


def test_filter_has_only_what_is_asked():
    assert finish.build_filter(None, None) is None
    assert finish.build_filter("hook.ass", None) == "subtitles=hook.ass"
    assert finish.build_filter(None, 4.0).startswith("zoompan=")


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
async def test_finish_really_trims_and_renders(tmp_path):
    video = tmp_path / "clip.mp4"
    shutil.copy(SAMPLE, video)
    full = await frames.probe_duration(str(video))
    assert await finish.finish(str(video), (2.0, full - 1.0), "He jumped 💀", 5.0)
    assert await frames.probe_duration(str(video)) == pytest.approx(full - 3.0, abs=0.3)
    assert not list(tmp_path.glob("*.finish.mp4"))


async def test_broken_effects_fall_back_to_plain_trim(tmp_path, monkeypatch):
    async def boom(*a):
        raise RuntimeError("ffmpeg exploded")
    async def dur(p):
        return 30.0
    trims = []
    async def plain(path, s, e):
        trims.append((s, e))
        return True
    monkeypatch.setattr(finish, "_run_in", boom)
    monkeypatch.setattr(finish, "probe_duration", dur)
    monkeypatch.setattr(cut, "apply_cut", plain)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    assert await finish.finish(str(video), (5.0, 20.0), "Title", 8.0) is True
    assert trims == [(5.0, 20.0)]
