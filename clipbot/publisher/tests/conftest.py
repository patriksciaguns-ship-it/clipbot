"""Helpers for publisher tests. Uses the root `cfg` fixture (tmp DB, tmp kill switch)."""
from datetime import timedelta

import pytest

from clipbot import db
from clipbot.models import Clip, ClipStatus, utcnow
from clipbot.publisher import posting
from clipbot.publisher.fixtures import PLACEHOLDER_BYTES


class FakeUploader:
    """Async uploader that records calls and can fail the first N times."""

    def __init__(self, fail_times: int = 0, error: Exception | None = None):
        self.calls = 0
        self.fail_times = fail_times
        self.error = error or ConnectionError("network hiccup")

    async def __call__(self, clip, cfg):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.error
        return f"https://youtube.com/shorts/vid{self.calls}"


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(posting, "RETRY_BASE_SECONDS", 0)


@pytest.fixture
def uploader():
    return FakeUploader()


@pytest.fixture
def make_clip(cfg):
    """make_clip(status=..., streamer=..., **fields) -> Clip, stored in the DB with a fake video."""
    counter = {"n": 0}

    def _make(status=ClipStatus.APPROVED, streamer="allowed_streamer", with_file=True, **fields):
        counter["n"] += 1
        data = dict(title=f"Clip {counter['n']}", caption="caption", hashtags=["#gaming"],
                    virality_score=7.0, created_at=utcnow() - timedelta(hours=counter["n"]))
        clip = Clip(streamer=streamer, status=status, **{**data, **fields})
        if with_file:
            path = cfg.edited_dir / f"{clip.id}.mp4"
            path.write_bytes(PLACEHOLDER_BYTES)
            clip.edited_path = str(path)
        assert db.insert_clip(cfg.db_path, clip)
        return clip

    return _make


def feedback_rows(cfg, clip_id):
    with db.connect(cfg.db_path) as conn:
        rows = conn.execute("SELECT decision, note FROM feedback WHERE clip_id = ? ORDER BY id", (clip_id,))
        return [tuple(r) for r in rows.fetchall()]
