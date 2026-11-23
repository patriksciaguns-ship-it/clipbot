"""Our own rolling stream recording, used when Twitch won't let us create clips on a channel."""
import os
import subprocess
import time

import pytest

from clipbot import db, detector
from clipbot.detector import recorder
from clipbot.detector.recorder import StreamRecorder
from clipbot.detector.spike import Trigger
from clipbot.detector.twitch_api import HelixError
from clipbot.models import ClipStatus

FFMPEG = recorder._bin("ffmpeg")
FFPROBE = recorder._bin("ffprobe")
needs_ffmpeg = pytest.mark.skipif(subprocess.run([FFMPEG, "-version"], capture_output=True).returncode != 0,
                                  reason="ffmpeg not installed")


def make_segments(rec: StreamRecorder, count: int, age_seconds: float = 0) -> None:
    """Write `count` real 5s MPEG-TS segments (video + AAC audio), newest last."""
    for i in range(count):
        path = rec.dir / f"seg{i}.ts"
        subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30",
                        "-f", "lavfi", "-i", "sine=frequency=440", "-t", "5", "-c:v", "libx264",
                        "-c:a", "aac", "-f", "mpegts", str(path)], check=True)
        t = time.time() - age_seconds - (count - i)
        os.utime(path, (t, t))


def duration(path) -> float:
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    return float(out.stdout)


@needs_ffmpeg
async def test_cut_joins_newest_segments_into_mp4(tmp_path, monkeypatch):
    monkeypatch.setattr(recorder, "AFTER_TRIGGER_WAIT", 0)
    rec = StreamRecorder("chan", tmp_path)
    make_segments(rec, 4)
    out = await rec.cut(tmp_path / "out.mp4")
    assert 19 < duration(out) < 21           # 4 x 5s
    assert not (tmp_path / "out.txt").exists()   # concat list cleaned up


@needs_ffmpeg
async def test_cut_ignores_segments_older_than_the_buffer(tmp_path, monkeypatch):
    monkeypatch.setattr(recorder, "AFTER_TRIGGER_WAIT", 0)
    rec = StreamRecorder("chan", tmp_path)
    make_segments(rec, 2, age_seconds=3600)   # leftovers from an hour ago
    with pytest.raises(RuntimeError, match="buffer is empty"):
        await rec.cut(tmp_path / "out.mp4")


def test_is_recording_only_with_fresh_segments(tmp_path):
    rec = StreamRecorder("chan", tmp_path)
    assert not rec.is_recording()
    seg = rec.dir / "seg0.ts"
    seg.write_bytes(b"x")
    assert rec.is_recording()
    old = time.time() - 120
    os.utime(seg, (old, old))
    assert not rec.is_recording()


class FakeHelix:
    def __init__(self, create_error=None):
        self.create_error = create_error
        self.created = 0

    async def get_user_id(self, login):
        return "123"

    async def get_stream(self, user_id):
        return {"viewer_count": 50_000}

    async def create_clip(self, user_id):
        self.created += 1
        raise self.create_error or AssertionError("should not ask Twitch")

    async def sleep(self, s):
        pass


class FakeRecorder:
    channel = "allowed_streamer"

    def is_recording(self):
        return True

    async def cut(self, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"mp4")
        return dest


def trigger():
    return Trigger(channel="allowed_streamer", ts=time.time(), zscore=5.0, count=40, unique_chatters=30,
                   hype_ratio=0.8, chat_sample=["KEKW"] * 5)


async def test_spike_on_recorded_channel_is_cut_from_recording(cfg, monkeypatch):
    helix = FakeHelix()
    monkeypatch.setitem(detector._recorders, "allowed_streamer", (FakeRecorder(), None))
    await detector.handle_trigger(cfg, helix, trigger())
    [clip] = db.get_by_status(cfg.db_path, ClipStatus.DOWNLOADED)
    assert helix.created == 0 and clip.raw_path.endswith(f"{clip.id}.mp4")


async def test_twitch_not_authorized_starts_recording(cfg, monkeypatch):
    started = []
    monkeypatch.setattr(detector, "start_recorder", lambda c, ch: started.append(ch))
    err = HelixError('POST /clips failed: 403 {"message":"User not authorized to create clips."}')
    await detector.handle_trigger(cfg, FakeHelix(create_error=err), trigger())
    assert started == ["allowed_streamer"]
    assert len(db.get_by_status(cfg.db_path, ClipStatus.FAILED)) == 1


async def test_reconnecting_recorder_never_falls_back_to_twitch(cfg, monkeypatch):
    class Reconnecting(FakeRecorder):
        def is_recording(self):
            return False
    helix = FakeHelix()
    monkeypatch.setitem(detector._recorders, "allowed_streamer", (Reconnecting(), None))
    await detector.handle_trigger(cfg, helix, trigger())
    assert helix.created == 0
    [clip] = db.get_by_status(cfg.db_path, ClipStatus.FAILED)
    assert "reconnecting" in clip.reason


async def test_blocked_channel_is_remembered_across_restarts(cfg, monkeypatch):
    monkeypatch.setattr(detector, "start_recorder", lambda c, ch: None)
    err = HelixError('POST /clips failed: 403 {"message":"User not authorized to create clips."}')
    await detector.handle_trigger(cfg, FakeHelix(create_error=err), trigger())
    await detector.handle_trigger(cfg, FakeHelix(create_error=err), trigger())
    assert detector.blocked_channels(cfg) == {"allowed_streamer"}
    assert detector._blocked_file(cfg).read_text() == "allowed_streamer\n"


async def test_frozen_ffmpeg_is_killed(tmp_path, monkeypatch):
    """ffmpeg that stays alive but writes nothing must be restarted, not left hanging forever."""
    monkeypatch.setattr(recorder, "STALL_SECONDS", 0.3)
    monkeypatch.setattr(recorder, "STALL_CHECK_SECONDS", 0.1)
    monkeypatch.setattr(recorder, "_bin", lambda name: "sleep")
    rec = StreamRecorder("chan", tmp_path)
    real_exec = recorder.asyncio.create_subprocess_exec

    async def fake_exec(*args, **kw):          # "ffmpeg" = `sleep 30`: alive, writes nothing
        return await real_exec("sleep", "30", stdout=kw.get("stdout"), stderr=kw.get("stderr"))
    monkeypatch.setattr(recorder.asyncio, "create_subprocess_exec", fake_exec)
    started = time.time()
    await rec._record("http://example.invalid/stream.m3u8")
    assert time.time() - started < 5
    assert rec._proc is None
