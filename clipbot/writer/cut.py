"""Trim the finished vertical clip to the part Claude picked (cut_start..cut_end).

Chat reacts AFTER the moment, so the raw clip usually has 15-20s of setup before anything happens.
Shorts viewers swipe away in 2 seconds, so we keep only the best part.
If anything goes wrong we keep the full clip (logged): a long clip beats no clip.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from clipbot.writer.frames import _bin, _run, probe_duration

log = logging.getLogger(__name__)

MIN_SECONDS = 10.0       # never cut a clip shorter than this
MIN_SAVING = 1.5         # don't re-encode just to shave off a second
CUT_TIMEOUT = 180


def plan_cut(duration: float, start: float, end: float) -> tuple[float, float] | None:
    """Clamp Claude's cut to the clip. None = keep the whole clip."""
    start, end = max(0.0, start), min(duration, end)
    if end - start < MIN_SECONDS:
        return None
    if duration - (end - start) < MIN_SAVING:
        return None
    return start, end


async def apply_cut(path: str, start: float, end: float) -> bool:
    """Trim `path` in place. Returns True if it was cut."""
    try:
        duration = await probe_duration(path)
        plan = plan_cut(duration, start, end)
        if plan is None:
            log.info("cut: keeping all %.1fs of %s (asked %.1f-%.1f)", duration, path, start, end)
            return False
        start, end = plan
        tmp = Path(path).with_suffix(".cut.mp4")
        await _run(_bin("ffmpeg"), "-v", "error", "-y", "-ss", f"{start:.2f}", "-i", path,
                   "-t", f"{end - start:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                   "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
                   str(tmp), timeout=CUT_TIMEOUT)
        os.replace(tmp, path)
        log.info("cut: %s %.1fs -> %.1fs (kept %.1f-%.1f)", path, duration, end - start, start, end)
        return True
    except Exception as e:
        log.warning("cut: could not trim %s, keeping the full clip: %s", path, e)
        Path(path).with_suffix(".cut.mp4").unlink(missing_ok=True)
        return False
