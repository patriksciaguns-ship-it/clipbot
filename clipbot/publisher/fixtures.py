"""Fake clips for tests and for `python -m clipbot.publisher --fixtures` (dashboard demo)."""
from __future__ import annotations

import logging
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

from clipbot import db
from clipbot.config import Config
from clipbot.models import Clip, ClipStatus, utcnow

log = logging.getLogger(__name__)

PLACEHOLDER_BYTES = b"\x00\x00\x00\x18ftypmp42fake-clipbot-video"

FIXTURE_CLIPS = [
    dict(streamer="allowed_streamer", title="He clutched a 1v5 with a pistol", virality_score=9.1,
         caption="Chat could not believe this one", hashtags=["#gaming", "#clutch"],
         reason="Huge chat spike, clear payoff in the first 3 seconds"),
    dict(streamer="allowed_streamer", title="<script>alert('xss')</script> rage quit", virality_score=7.4,
         caption="Keyboard did not survive", hashtags=["fail"],
         reason="Funny reaction, strong hook"),
    dict(streamer="no_permission", title="Streamer without permission", virality_score=8.0,
         caption="Approve must be refused for this one", hashtags=["#nope"],
         reason="Should never be posted"),
]


DRY_RUN_EDITED = Path(__file__).resolve().parents[2] / "dryrun" / "clips" / "edited"


def make_video(path: Path, *, real: bool = False) -> None:
    """Write a demo mp4. real=True prefers the real short made by `main.py --dry-run`,
    then an ffmpeg test pattern, then placeholder bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if real:
        made = sorted(DRY_RUN_EDITED.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        if made:
            shutil.copyfile(made[-1], path)
            return
        log.info("no dry-run short found; run `python main.py --dry-run` for a realistic demo video")
    ffmpeg = shutil.which("ffmpeg") or ("/opt/homebrew/bin/ffmpeg" if Path("/opt/homebrew/bin/ffmpeg").exists() else None)
    if real and ffmpeg:
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=1080x1920:rate=30",
               "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2", "-c:v", "libx264",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            return
        log.warning("ffmpeg failed (%s); writing placeholder bytes instead", result.stderr.strip()[:200])
    path.write_bytes(PLACEHOLDER_BYTES)


def seed_fixture_clips(cfg: Config, *, real_video: bool = False) -> list[str]:
    """Insert FIXTURE_CLIPS as pending_review clips with edited files. Returns their ids."""
    ids = []
    sample = cfg.edited_dir / "_fixture_sample.mp4"
    make_video(sample, real=real_video)
    for i, data in enumerate(FIXTURE_CLIPS):
        clip = Clip(status=ClipStatus.PENDING_REVIEW, created_at=utcnow() - timedelta(minutes=10 * (i + 1)),
                    chat_sample=["KEKW", "NO WAY", "<b>clip it</b>"], **data)
        path = cfg.edited_dir / f"{clip.id}.mp4"
        shutil.copyfile(sample, path)
        clip.edited_path = str(path)
        db.insert_clip(cfg.db_path, clip)
        ids.append(clip.id)
    return ids
