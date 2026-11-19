"""Grab a few still frames from a clip so Claude can SEE the moment, not just read it.

GTA moments are often visual (a crash, a chase, something weird on screen) with little speech,
so frames make the virality score and the title much better.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

FRAME_COUNT = 4
FRAME_WIDTH = 540                         # half of 1080: plenty for judging, ~700 tokens per frame
POSITIONS = (0.12, 0.38, 0.62, 0.88)      # spread through the clip, skipping the very start/end
TIMEOUT_SECONDS = 30


def _bin(name: str) -> str | None:
    full = Path(f"/opt/homebrew/opt/ffmpeg-full/bin/{name}")
    return os.environ.get(f"{name.upper()}_BIN") or (str(full) if full.exists() else shutil.which(name))


async def _run(*cmd: str) -> bytes:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"{Path(cmd[0]).name} timed out")
    if proc.returncode != 0:
        raise RuntimeError(f"{Path(cmd[0]).name} exit {proc.returncode}: {err.decode(errors='replace')[-200:]}")
    return out


async def extract_frames(video_path: str | None) -> list[str]:
    """Return up to FRAME_COUNT base64 JPEG frames. Empty list if anything goes wrong (logged)."""
    ffmpeg, ffprobe = _bin("ffmpeg"), _bin("ffprobe")
    if not video_path or not Path(video_path).is_file() or not ffmpeg or not ffprobe:
        log.warning("frames: skipping (video=%s ffmpeg=%s)", video_path, bool(ffmpeg))
        return []
    try:
        duration = float((await _run(ffprobe, "-v", "error", "-show_entries", "format=duration",
                                     "-of", "default=nw=1:nk=1", video_path)).strip())
        frames = []
        for pos in POSITIONS[:FRAME_COUNT]:
            jpeg = await _run(ffmpeg, "-v", "error", "-ss", f"{duration * pos:.2f}", "-i", video_path,
                              "-frames:v", "1", "-vf", f"scale={FRAME_WIDTH}:-2", "-q:v", "5",
                              "-f", "image2pipe", "-vcodec", "mjpeg", "-")
            if jpeg:
                frames.append(base64.b64encode(jpeg).decode())
        return frames
    except Exception as e:
        log.warning("frames: could not extract frames from %s: %s (scoring text-only)", video_path, e)
        return []
