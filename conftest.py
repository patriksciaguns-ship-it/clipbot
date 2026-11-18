"""Shared pytest fixtures available to every test in the repo."""
import pytest

from clipbot import db
from clipbot.config import Config, StreamerConfig, Crop


@pytest.fixture
def cfg(tmp_path):
    c = Config(
        streamers=[
            StreamerConfig("allowed_streamer", permission=True, facecam=Crop(1440, 780, 480, 300)),
            StreamerConfig("no_permission", permission=False),
        ],
        db_path=str(tmp_path / "test.db"),
        clips_dir=str(tmp_path / "clips"),
        kill_switch_path=str(tmp_path / "KILL"),
    )
    db.init_db(c.db_path)
    c.raw_dir.mkdir(parents=True, exist_ok=True)
    c.edited_dir.mkdir(parents=True, exist_ok=True)
    return c
