"""Try the writer by hand on a throwaway database.

    python -m clipbot.writer --transcript "NO WAY he just did that" --streamer someone --offline
    python -m clipbot.writer --transcript "..." --streamer someone --chat "KEKW" --chat "CLIP IT"
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import tempfile
from pathlib import Path

from clipbot import db
from clipbot.config import Config, StreamerConfig, load_config
from clipbot.models import Clip, ClipStatus
from clipbot.writer import write_clip


def main() -> None:
    p = argparse.ArgumentParser(description="Run the ClipBot writer on one fake clip.")
    p.add_argument("--transcript", required=True)
    p.add_argument("--streamer", required=True)
    p.add_argument("--chat", action="append", default=[], help="a chat line (repeatable)")
    p.add_argument("--offline", action="store_true", help="use canned replies, no network")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    # Real config for the API key / model / thresholds if it exists, otherwise defaults.
    cfg = load_config() if Path("config.yaml").exists() else Config()

    with tempfile.TemporaryDirectory() as tmp:
        cfg.db_path = str(Path(tmp) / "writer_cli.db")
        cfg.streamers = [StreamerConfig(args.streamer, permission=True)]  # temp db only
        db.init_db(cfg.db_path)
        clip = Clip(streamer=args.streamer, transcript=args.transcript,
                    chat_sample=args.chat, status=ClipStatus.EDITED)
        db.insert_clip(cfg.db_path, clip)

        status = asyncio.run(write_clip(clip.id, cfg, offline=args.offline))
        saved = db.get_clip(cfg.db_path, clip.id)
        print(json.dumps({
            "status": status.value,
            "title": saved.title,
            "caption": saved.caption,
            "hashtags": saved.hashtags,
            "virality_score": saved.virality_score,
            "reason": saved.reason,
        }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
