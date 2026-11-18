"""Generate fixtures/sample_stream.mp4: a fake 20s 1920x1080 "stream" for tests and dry runs.

- Gameplay-ish moving test pattern.
- An orange "FACECAM" box at x=1440,y=780,w=480,h=300 (matches config.yaml's example crop).
- 1.5s of silence, then real speech (macOS `say`) so whisper has words to find.

Run from the repo root:  ./venv/bin/python -m clipbot.editor.make_sample
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from clipbot.editor.ffmpeg import ffmpeg_bin

OUT = Path("fixtures/sample_stream.mp4")
SPEECH = "Oh my god, no way! Did you see that? Clip it, clip it! That was insane."
DURATION = 20
SILENCE_MS = 1500


def make_sample(out: Path = OUT) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        speech = Path(tmp) / "speech.aiff"
        subprocess.run(["say", "-o", str(speech), SPEECH], check=True)

        video = (
            f"testsrc2=size=1920x1080:rate=30:duration={DURATION},"
            "drawbox=x=1440:y=780:w=480:h=300:color=orange@1:t=fill,"
            "drawbox=x=1440:y=780:w=480:h=300:color=white@1:t=8,"
            "drawtext=text='FACECAM':x=1440+(480-tw)/2:y=780+(300-th)/2:fontsize=72:fontcolor=black"
        )
        audio = (
            f"[1:a]aresample=48000,pan=stereo|c0=c0|c1=c0,"
            f"adelay={SILENCE_MS}|{SILENCE_MS},apad,atrim=0:{DURATION}[a]"
        )
        cmd = [
            ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", video,
            "-i", str(speech),
            "-filter_complex", audio,
            "-map", "0:v", "-map", "[a]",
            "-c:v", "libx264", "-preset", "veryslow", "-crf", "36", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "64k",
            "-t", str(DURATION), "-movflags", "+faststart",
            str(out),
        ]
        subprocess.run(cmd, check=True)
    return out


if __name__ == "__main__":
    path = make_sample(Path(sys.argv[1]) if len(sys.argv) > 1 else OUT)
    print(f"wrote {path} ({path.stat().st_size / 1e6:.2f} MB)")
