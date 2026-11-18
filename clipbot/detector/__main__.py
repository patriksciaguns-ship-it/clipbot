"""Manual testing:

    python -m clipbot.detector --replay fixtures/chat_replay.log --video some.mp4
    python -m clipbot.detector              # live mode (needs .env), Ctrl+C to stop
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from clipbot import db
from clipbot.config import load_config
from clipbot.detector import run_detector


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m clipbot.detector")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--replay", type=Path, help="recorded chat log (no network)")
    p.add_argument("--video", type=Path, help="mp4 used as the 'downloaded' clip in replay mode")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    db.init_db(cfg.db_path)
    cfg.raw_dir.mkdir(parents=True, exist_ok=True)
    try:
        asyncio.run(run_detector(cfg, replay_log=args.replay, replay_video=args.video))
    except KeyboardInterrupt:
        logging.info("bye")


if __name__ == "__main__":
    main()
