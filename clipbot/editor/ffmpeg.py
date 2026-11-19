"""Everything that talks to ffmpeg/ffprobe: finding the binaries, probing, building and running commands.

The command/filtergraph builders are pure functions so they're easy to unit-test.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from clipbot.config import Crop

log = logging.getLogger(__name__)

# Output format
OUT_W, OUT_H = 1080, 1920
TOP_H = 1152                 # gameplay area in the facecam layout (60%)
CAM_H = OUT_H - TOP_H        # facecam area (768)
FPS = 30
MAX_DURATION = 45.0          # hard cap on the output length

# Dead-air trimming
SILENCE_DB = -35
SILENCE_MIN = 0.4            # seconds of quiet that count as silence
SILENCE_SCAN = 8.0           # only look at the first N seconds
MAX_TRIM = 5.0               # never cut more than this off the start

FFMPEG_FULL_DIR = Path("/opt/homebrew/opt/ffmpeg-full/bin")


class FFmpegError(RuntimeError):
    pass


# ---------- finding the binaries ----------

def _find(name: str, env_var: str) -> str:
    """Order: env var, Homebrew ffmpeg-full (has libass), then whatever is on PATH."""
    if os.environ.get(env_var):
        return os.environ[env_var]
    full = FFMPEG_FULL_DIR / name
    if full.exists():
        return str(full)
    found = shutil.which(name)
    if not found:
        raise FFmpegError(f"{name} not found. Install it with: brew install ffmpeg-full")
    return found


@cache
def ffmpeg_bin() -> str:
    return _find("ffmpeg", "FFMPEG_BIN")


@cache
def ffprobe_bin() -> str:
    return _find("ffprobe", "FFPROBE_BIN")


@cache
def check_subtitles_filter() -> None:
    """Captions need the libass `subtitles` filter. Plain Homebrew `ffmpeg` doesn't have it."""
    out = subprocess.run([ffmpeg_bin(), "-hide_banner", "-filters"],
                         capture_output=True, text=True, check=True).stdout
    if not re.search(r"^\s*\S+\s+subtitles\s", out, re.MULTILINE):
        raise FFmpegError(
            f"{ffmpeg_bin()} has no 'subtitles' filter (needs libass). "
            "Fix: brew install ffmpeg-full  (or set FFMPEG_BIN to an ffmpeg built with libass)"
        )


# ---------- running ----------

def _tail(text: str, lines: int = 25) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


async def run(args: list[str], cwd: str | Path | None = None) -> str:
    """Run a command without blocking the event loop. Returns stderr (where ffmpeg logs)."""
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    err = stderr.decode(errors="replace")
    if proc.returncode != 0:
        log.error("command failed (exit %s): %s\n--- stderr tail ---\n%s",
                  proc.returncode, " ".join(args[:3]), _tail(err))
        raise FFmpegError(f"{Path(args[0]).name} exited with {proc.returncode}: {_tail(err, 5)}")
    return err if not stdout else stdout.decode(errors="replace") + err


@dataclass
class VideoInfo:
    width: int
    height: int
    duration: float
    has_audio: bool


async def probe(path: str | Path) -> VideoInfo:
    out = await run([ffprobe_bin(), "-v", "error", "-print_format", "json",
                     "-show_streams", "-show_format", str(path)])
    data = json.loads(out[out.index("{"):])
    video = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    if video is None:
        raise FFmpegError(f"no video stream in {path}")
    return VideoInfo(
        width=int(video["width"]),
        height=int(video["height"]),
        duration=float(data["format"].get("duration", 0)),
        has_audio=any(s["codec_type"] == "audio" for s in data["streams"]),
    )


# ---------- dead air ----------

def parse_leading_silence(stderr: str, scanned: float) -> float:
    """From silencedetect output, return where the silence that starts at 0 ends (0 if none)."""
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", stderr)]
    if not starts or starts[0] > 0.05:
        return 0.0
    end = ends[0] if ends else scanned   # no end = silent for the whole scan
    return min(end, MAX_TRIM)


async def detect_leading_silence(path: str | Path) -> float:
    stderr = await run([
        ffmpeg_bin(), "-hide_banner", "-nostats", "-t", str(SILENCE_SCAN), "-i", str(path),
        "-af", f"silencedetect=noise={SILENCE_DB}dB:d={SILENCE_MIN}", "-vn", "-f", "null", "-",
    ])
    return parse_leading_silence(stderr, SILENCE_SCAN)


# ---------- building the edit ----------

CROP_REF_W, CROP_REF_H = 1920, 1080   # facecam crops in config.yaml are measured on a 1080p frame


def scale_crop(crop: Crop, src_w: int, src_h: int) -> Crop:
    """Config crops are in 1920x1080 pixels; rescale them for 720p (or any other size) sources."""
    if (src_w, src_h) == (CROP_REF_W, CROP_REF_H):
        return crop
    sx, sy = src_w / CROP_REF_W, src_h / CROP_REF_H
    return Crop(round(crop.x * sx), round(crop.y * sy), round(crop.w * sx), round(crop.h * sy))


def clamp_crop(crop: Crop, src_w: int, src_h: int) -> Crop:
    """Scale the crop to the source size, then keep it inside the frame (a bad config must not
    crash ffmpeg). Width/height are kept even and at least 2px."""
    crop = scale_crop(crop, src_w, src_h)
    x = max(0, min(crop.x, src_w - 2))
    y = max(0, min(crop.y, src_h - 2))
    w = max(2, min(crop.w, src_w - x))
    h = max(2, min(crop.h, src_h - y))
    return Crop(x, y, w - w % 2, h - h % 2)


def build_filtergraph(src_w: int, src_h: int, crop: Crop | None,
                      ass_file: str | None, has_audio: bool = True) -> str:
    """Video -> [v], audio -> [a].

    With a facecam crop: gameplay on top (1080x1152), facecam below (1080x768).
    Without: blurred zoomed background + full gameplay frame centered.
    """
    if crop:
        c = clamp_crop(crop, src_w, src_h)
        video = (
            "[0:v]split=2[game][cam];"
            f"[game]scale={OUT_W}:{TOP_H}:force_original_aspect_ratio=increase,"
            f"crop={OUT_W}:{TOP_H}[top];"
            f"[cam]crop={c.w}:{c.h}:{c.x}:{c.y},"
            f"scale={OUT_W}:{CAM_H}:force_original_aspect_ratio=increase,"
            f"crop={OUT_W}:{CAM_H}[bottom];"
            "[top][bottom]vstack=inputs=2[stacked]"
        )
    else:
        video = (
            "[0:v]split=2[bgsrc][fgsrc];"
            f"[bgsrc]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase,"
            f"crop={OUT_W}:{OUT_H},boxblur=20:2[bg];"
            f"[fgsrc]scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=decrease:"
            "force_divisible_by=2[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2[stacked]"
        )
    finish = f"[stacked]fps={FPS},setsar=1"
    if ass_file:
        finish += f",subtitles={ass_file}"
    video += f";{finish},format=yuv420p[v]"

    if has_audio:
        audio = "[0:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]"
    else:
        audio = "anullsrc=r=48000:cl=stereo[a]"   # keep an audio track so platforms are happy
    return f"{video};{audio}"


def build_edit_command(src: str | Path, out: str | Path, start: float, duration: float,
                       filtergraph: str) -> list[str]:
    """`-ss` before `-i` makes output timestamps start at 0, so caption times are relative
    to the trimmed start."""
    return [
        ffmpeg_bin(), "-y", "-hide_banner", "-nostats",
        "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(src),
        "-filter_complex", filtergraph,
        "-map", "[v]", "-map", "[a]",
        "-t", f"{duration:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
        "-r", str(FPS),
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
        "-movflags", "+faststart",
        str(out),
    ]


def build_extract_audio_command(src: str | Path, out_wav: str | Path,
                                start: float, duration: float) -> list[str]:
    """16kHz mono wav of exactly the trimmed segment, for whisper."""
    return [
        ffmpeg_bin(), "-y", "-hide_banner", "-nostats",
        "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(src),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out_wav),
    ]
