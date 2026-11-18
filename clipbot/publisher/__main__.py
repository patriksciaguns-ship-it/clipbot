"""Run the review dashboard.

    ./venv/bin/python -m clipbot.publisher                     # uses config.yaml + .env
    ./venv/bin/python -m clipbot.publisher --host 0.0.0.0      # reachable from your phone on the same Wi-Fi
    ./venv/bin/python -m clipbot.publisher --fixtures          # demo with fake clips, nothing is really uploaded

Note: the dashboard has no login. Only use --host 0.0.0.0 on a network you trust.
"""
from __future__ import annotations

import argparse
import dataclasses
import logging
import tempfile
from pathlib import Path

import uvicorn

from clipbot import db
from clipbot.config import Config, StreamerConfig, load_config
from clipbot.models import Clip
from clipbot.publisher.dashboard import create_app
from clipbot.publisher.fixtures import seed_fixture_clips


async def _fake_upload(clip: Clip, cfg: Config) -> str:
    return f"https://youtube.com/shorts/FAKE-{clip.id}"


def fixture_config(base: Config) -> Config:
    """A throwaway copy of the config: temp DB/clips dir, fake streamers, real uploads off."""
    tmp = Path(tempfile.mkdtemp(prefix="clipbot_fixtures_"))
    cfg = dataclasses.replace(
        base,
        streamers=[StreamerConfig("allowed_streamer", permission=True),
                   StreamerConfig("no_permission", permission=False)],
        db_path=str(tmp / "fixtures.db"),
        clips_dir=str(tmp / "clips"),
        kill_switch_path=str(tmp / "KILL"),
        enable_youtube=True, enable_tiktok=False, enable_instagram=False,
    )
    db.init_db(cfg.db_path)
    seed_fixture_clips(cfg, real_video=True)
    print(f"Fixture data in {tmp}  (touch {cfg.kill_switch_path} to test the kill switch)")
    return cfg


def main() -> None:
    parser = argparse.ArgumentParser(description="ClipBot review dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--fixtures", action="store_true", help="seed a temp DB with fake clips (no real uploads)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    if args.fixtures:
        app = create_app(fixture_config(cfg), uploaders={"youtube": _fake_upload})
    else:
        app = create_app(cfg)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
