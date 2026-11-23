"""Finish a clip in one re-encode: trim to Claude's cut, show the title as a hook, punch in on the payoff.

- Hook title: the clip's title in a bold box near the top for the first HOOK_SECONDS, so a viewer
  scrolling past knows in a second why to keep watching. Emoji are dropped (the font has none).
- Punch-in: a quick ZOOM push-in at the moment Claude marked (moment_at), held briefly, then eased
  back out. It makes the payoff hit harder without hiding anything.

Runs only after Claude has picked the cut and the title. Any failure falls back to the plain trim
(cut.apply_cut), so an effect can never cost a clip.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import unicodedata
from pathlib import Path

from clipbot.writer import cut as cutter
from clipbot.writer.frames import _bin, probe_duration

log = logging.getLogger(__name__)

W, H = 1080, 1920
HOOK_SECONDS = 2.8
HOOK_FONT = "Arial Black"
HOOK_SIZE = 72
HOOK_TOP = 260              # px from the top: below the Shorts/TikTok top bar
ZOOM = 0.12                 # 12% push-in
ZOOM_IN, ZOOM_HOLD, ZOOM_OUT = 0.18, 1.1, 0.45   # seconds
ZOOM_LEAD = 0.1             # start pushing in just before the payoff frame
FINISH_TIMEOUT = 300
FPS = 30                    # the editor always outputs 30 fps


async def _run_in(cwd: str, cmd: list[str]) -> None:
    """Run ffmpeg with its own working folder (never os.chdir: the whole bot shares one)."""
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=cwd, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), FINISH_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError("ffmpeg timed out")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg exit {proc.returncode}: {err.decode(errors='replace')[-300:]}")


def hook_text(title: str) -> str:
    """Title as it goes on screen: no emoji/symbols the font can't draw, no #Shorts, no ASS tags."""
    text = re.sub(r"#shorts\b", "", title or "", flags=re.IGNORECASE)
    text = "".join(ch for ch in text
                   if ord(ch) <= 0xFFFF and unicodedata.category(ch) not in ("So", "Cs", "Co", "Cn")
                   and not 0xFE00 <= ord(ch) <= 0xFE0F)
    text = text.replace("\\", "/").replace("{", "(").replace("}", ")")
    return " ".join(text.split())


def build_hook_ass(title: str, seconds: float = HOOK_SECONDS) -> str | None:
    text = hook_text(title)
    if not text:
        return None
    end = f"0:00:{seconds:05.2f}"
    # BorderStyle 3 = opaque box behind the text (OutlineColour, here 25% transparent black).
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Hook,{HOOK_FONT},{HOOK_SIZE},&H00FFFFFF,&H00FFFFFF,&H40000000,&H00000000,-1,0,0,0,100,100,0,0,3,16,0,8,110,110,{HOOK_TOP},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,{end},Hook,,0,0,0,,{{\\fad(80,350)\\fscx88\\fscy88\\t(0,160,\\fscx100\\fscy100)}}{text}
"""


def zoom_expr(t0: float, fps: int = FPS) -> str:
    """Zoom factor per frame (zoompan's `in` = input frame number): 1 -> 1+ZOOM (smoothstep)
    at t0, hold, ease back to 1."""
    t0 = max(0.0, t0 - ZOOM_LEAD)
    t = f"(in/{fps})"
    rise = f"clip(({t}-{t0:.3f})/{ZOOM_IN},0,1)"
    fall = f"clip(({t}-{t0 + ZOOM_IN + ZOOM_HOLD:.3f})/{ZOOM_OUT},0,1)"
    def smooth(x: str) -> str:
        return f"({x})*({x})*(3-2*({x}))"
    return f"(1+{ZOOM}*({smooth(rise)}-{smooth(fall)}))"


def build_filter(hook_file: str | None, moment: float | None) -> str | None:
    """-vf chain for the finish, or None if there's nothing to add."""
    steps = []
    if moment is not None:
        z = zoom_expr(moment)
        # zoompan keeps the frame size fixed and zooms on the centre (d=1: one output frame per input)
        steps += [f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps={FPS}",
                  "setsar=1"]
    if hook_file:
        steps.append(f"subtitles={hook_file}")
    return ",".join(steps) if steps else None


async def finish(path: str, cut: tuple[float, float] | None, title: str | None, moment_at: float | None,
                 *, hook: bool = True, zoom: bool = True) -> bool:
    """Trim + hook + punch-in, in place. Returns True if the file was re-encoded."""
    try:
        duration = await probe_duration(path)
        plan = cutter.plan_cut(duration, *cut) if cut else None
        start, end = plan or (0.0, duration)
        length = end - start
        moment = None
        if zoom and moment_at is not None:
            rel = moment_at - start
            if 0.3 <= rel <= length - (ZOOM_IN + 0.3):
                moment = rel
        ass = build_hook_ass(title or "", min(HOOK_SECONDS, length / 2)) if hook else None
        if plan is None and moment is None and ass is None:
            log.info("finish: nothing to do for %s", path)
            return False

        with tempfile.TemporaryDirectory(prefix="clipbot_finish_") as work:
            hook_file = None
            if ass:
                hook_file = "hook.ass"   # plain name + cwd: no filter escaping for odd paths
                (Path(work) / hook_file).write_text(ass, encoding="utf-8")
            vf = build_filter(hook_file, moment)
            tmp = Path(path).resolve().with_suffix(".finish.mp4")
            cmd = [_bin("ffmpeg"), "-v", "error", "-y", "-ss", f"{start:.2f}", "-i", str(Path(path).resolve()),
                   "-t", f"{length:.2f}"]
            if vf:
                cmd += ["-vf", vf]
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(tmp)]
            await _run_in(work, cmd)
        os.replace(tmp, path)
        log.info("finish: %s %.1fs -> %.1fs (kept %.1f-%.1f) hook=%s punch-in=%s", path, duration, length,
                 start, end, bool(ass), f"{moment:.1f}s" if moment is not None else "no")
        return True
    except Exception as e:
        log.warning("finish: effects failed for %s (%s), doing a plain trim instead", path, e)
        Path(path).resolve().with_suffix(".finish.mp4").unlink(missing_ok=True)
        return await cutter.apply_cut(path, *cut) if cut else False
