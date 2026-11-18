from datetime import timedelta

from clipbot import db
from clipbot.config import load_config
from clipbot.models import Clip, ClipStatus


def test_insert_get_update_roundtrip(cfg):
    c = Clip(streamer="allowed_streamer", chat_sample=["W", "KEKW"], hashtags=["#gta6"])
    assert db.insert_clip(cfg.db_path, c)
    db.update_status(cfg.db_path, c.id, ClipStatus.DOWNLOADED, raw_path="x.mp4", platform_urls={"youtube": "u"})
    got = db.get_clip(cfg.db_path, c.id)
    assert got.status is ClipStatus.DOWNLOADED
    assert got.chat_sample == ["W", "KEKW"] and got.platform_urls == {"youtube": "u"}
    assert [x.id for x in db.get_by_status(cfg.db_path, ClipStatus.DOWNLOADED)] == [c.id]


def test_dedupe_same_twitch_clip_id(cfg):
    a = Clip(streamer="s", twitch_clip_id="Abc")
    b = Clip(streamer="s", twitch_clip_id="Abc", created_at=a.created_at + timedelta(hours=1))
    assert db.insert_clip(cfg.db_path, a)
    assert not db.insert_clip(cfg.db_path, b)


def test_dedupe_45s_window(cfg):
    a = Clip(streamer="s")
    near = Clip(streamer="s", created_at=a.created_at + timedelta(seconds=30))
    far = Clip(streamer="s", created_at=a.created_at + timedelta(seconds=60))
    other = Clip(streamer="t", created_at=a.created_at)
    assert db.insert_clip(cfg.db_path, a)
    assert not db.insert_clip(cfg.db_path, near)
    assert db.insert_clip(cfg.db_path, far)
    assert db.insert_clip(cfg.db_path, other)


def test_load_config_example():
    c = load_config("config.yaml", env_file=None)
    assert c.auto_post is False
    assert all(s.twitch_login for s in c.streamers)
