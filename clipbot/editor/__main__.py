"""Edit one video by hand, without the rest of the pipeline.

    ./venv/bin/python -m clipbot.editor fixtures/sample_stream.mp4 --streamer example_streamer

Uses a throwaway database. The streamer's facecam crop comes from config.yaml
(unknown streamer = blurred-background layout).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import sys
import tempfile
from pathlib import Path

from clipbot import db
from clipbot.config import Config, load_config
from clipbot.editor import edit_clip
from clipbot.models import Clip, ClipStatus


def main() -> int:
    p = argparse.ArgumentParser(prog="python -m clipbot.editor")
    p.add_argument("input", type=Path)
    p.add_argument("--streamer", default="cli_test")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--out", type=Path, help="where to copy the result (default: next to input)")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    streamers = load_config(args.config, env_file=None).streamers if Path(args.config).exists() else []
    out = args.out or args.input.with_name(f"{args.input.stem}_vertical.mp4")

    with tempfile.TemporaryDirectory() as tmp:
        cfg = Config(streamers=streamers, db_path=f"{tmp}/cli.db", clips_dir=f"{tmp}/clips")
        db.init_db(cfg.db_path)
        clip = Clip(streamer=args.streamer, raw_path=str(args.input.resolve()),
                    status=ClipStatus.DOWNLOADED)
        db.insert_clip(cfg.db_path, clip)

        status = asyncio.run(edit_clip(clip.id, cfg))
        result = db.get_clip(cfg.db_path, clip.id)
        print(f"status: {status.value}")
        if status != ClipStatus.EDITED:
            return 1
        shutil.copy(result.edited_path, out)
        print(f"output: {out}")
        print(f"transcript: {result.transcript}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
