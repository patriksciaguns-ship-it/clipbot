"""Check every streamer's facecam crop against their newest raw clip (or live recording).

    ./venv/bin/python scripts/check_facecams.py [--out previews/]

Prints OK / NO FACE per streamer and saves a preview (full frame, crop drawn in red) so a moved
cam is easy to re-measure. Needs opencv-python-headless (see requirements.txt).
"""
from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipbot.config import load_config  # noqa: E402
from clipbot.editor import facecam, ffmpeg  # noqa: E402


def newest_video(cfg, login: str) -> Path | None:
    rec = sorted((Path(cfg.clips_dir) / "rec" / login).glob("seg*.ts"), key=lambda p: p.stat().st_mtime)
    with sqlite3.connect(cfg.db_path) as conn:
        rows = conn.execute("SELECT raw_path FROM clips WHERE streamer = ? AND raw_path IS NOT NULL "
                            "ORDER BY created_at DESC LIMIT 10", (login,)).fetchall()
    for (raw,) in rows:
        if Path(raw).is_file():
            return Path(raw)
    return rec[-1] if rec else None


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--out", default="clips/facecam_previews")
    args = p.parse_args()
    cfg = load_config(args.config)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for s in cfg.streamers:
        if not s.permission or not s.facecam:
            continue
        src = newest_video(cfg, s.twitch_login)
        if src is None:
            print(f"{s.twitch_login:16} no recent video to check")
            continue
        info = await ffmpeg.probe(src)
        score = await facecam.best_face_score(src, s.facecam, info, 0, info.duration)
        ok = None if score is None else score >= facecam.WEAK
        c = ffmpeg.clamp_crop(s.facecam, info.width, info.height)
        preview = out / f"{s.twitch_login}.jpg"
        await ffmpeg.run([ffmpeg.ffmpeg_bin(), "-v", "error", "-y", "-ss", f"{info.duration / 2:.1f}", "-i", str(src),
                          "-frames:v", "1", "-vf", f"drawbox={c.x}:{c.y}:{c.w}:{c.h}:color=red:t=6,scale=960:-2",
                          str(preview)])
        verdict = {True: f"OK ({score:.2f})", False: "NO FACE  <- re-measure", None: "could not check"}[ok]
        print(f"{s.twitch_login:16} {verdict:24} {src.name}  preview: {preview}")


if __name__ == "__main__":
    asyncio.run(main())
