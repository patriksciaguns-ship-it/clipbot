"""Grab a few still frames from a clip so Claude can SEE the moment, not just read it.

GTA moments are often visual (a crash, a chase, something weird on screen) with little speech,
so frames make the virality score and the title much better.

Frames come every ~2 seconds with their timestamp, so Claude can also tell WHEN the moment
happens and pick the best part of the clip to keep (see writer.cut).
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

EVERY_SECONDS = 2.0                       # one frame per 2s: enough to see when the moment happens
MAX_FRAMES = 20                           # longer clips get frames spaced further apart
FRAME_WIDTH = 360                         # 360x640 is ~300 tokens per frame, ~6k for a 40s clip
TIMEOUT_SECONDS = 60


def _bin(name: str) -> str | None:
    full = Path(f"/opt/homebrew/opt/ffmpeg-full/bin/{name}")
    return os.environ.get(f"{name.upper()}_BIN") or (str(full) if full.exists() else shutil.which(name))


async def _run(*cmd: str, timeout: float = TIMEOUT_SECONDS) -> bytes:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"{Path(cmd[0]).name} timed out")
    if proc.returncode != 0:
        raise RuntimeError(f"{Path(cmd[0]).name} exit {proc.returncode}: {err.decode(errors='replace')[-200:]}")
    return out


async def probe_duration(video_path: str) -> float:
    ffprobe = _bin("ffprobe")
    if not ffprobe:
        raise RuntimeError("ffprobe not found")
    return float((await _run(ffprobe, "-v", "error", "-show_entries", "format=duration",
                             "-of", "default=nw=1:nk=1", video_path)).strip())


async def extract_frames(video_path: str | None) -> list[tuple[float, str]]:
    """Return [(seconds into the clip, base64 JPEG), ...]. Empty list if anything goes wrong (logged)."""
    ffmpeg, ffprobe = _bin("ffmpeg"), _bin("ffprobe")
    if not video_path or not Path(video_path).is_file() or not ffmpeg or not ffprobe:
        log.warning("frames: skipping (video=%s ffmpeg=%s)", video_path, bool(ffmpeg))
        return []
    try:
        duration = await probe_duration(video_path)
        every = max(EVERY_SECONDS, duration / MAX_FRAMES)
        with tempfile.TemporaryDirectory(prefix="clipbot_frames_") as work:
            # One decode pass; frame n is the picture at ~n*every seconds (offset by half a step
            # so we never grab the black very first frame).
            await _run(ffmpeg, "-v", "error", "-ss", f"{every / 2:.2f}", "-i", video_path,
                       "-vf", f"fps=1/{every:.3f},scale={FRAME_WIDTH}:-2", "-q:v", "5",
                       "-frames:v", str(MAX_FRAMES), str(Path(work) / "f%03d.jpg"))
            files = sorted(Path(work).glob("f*.jpg"))
            return [(round(every / 2 + i * every, 1), base64.b64encode(f.read_bytes()).decode())
                    for i, f in enumerate(files)]
    except Exception as e:
        log.warning("frames: could not extract frames from %s: %s (scoring text-only)", video_path, e)
        return []
