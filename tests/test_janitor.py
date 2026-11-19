from datetime import timedelta

from clipbot import db, janitor
from clipbot.models import Clip, ClipStatus, utcnow


def make(cfg, status, days_old, name):
    raw = cfg.raw_dir / f"{name}.mp4"
    edited = cfg.edited_dir / f"{name}.mp4"
    raw.write_bytes(b"r" * 1000)
    edited.write_bytes(b"e" * 1000)
    clip = Clip(streamer=name, status=status, raw_path=str(raw), edited_path=str(edited),
                created_at=utcnow() - timedelta(days=days_old))
    db.insert_clip(cfg.db_path, clip)
    return clip, raw, edited


def test_cleans_only_what_is_safe(cfg):
    pending, p_raw, p_ed = make(cfg, ClipStatus.PENDING_REVIEW, 30, "pending")
    downloaded, d_raw, _ = make(cfg, ClipStatus.DOWNLOADED, 30, "downloaded")
    rejected, r_raw, r_ed = make(cfg, ClipStatus.REJECTED, 5, "rejected")
    fresh_rej, f_raw, f_ed = make(cfg, ClipStatus.REJECTED, 0.5, "fresh")
    posted_new, n_raw, n_ed = make(cfg, ClipStatus.POSTED, 5, "posted_new")
    posted_old, o_raw, o_ed = make(cfg, ClipStatus.POSTED, 20, "posted_old")

    freed = janitor.clean(cfg)

    assert p_ed.exists() and not p_raw.exists()        # waiting for review: video kept, raw gone
    assert d_raw.exists()                               # editor still needs the raw file
    assert not r_raw.exists() and not r_ed.exists()     # rejected 5 days ago: all gone
    assert f_raw.exists() and f_ed.exists()             # rejected today: kept for now
    assert n_ed.exists() and not n_raw.exists()         # posted recently: video kept
    assert not o_ed.exists()                            # posted 20 days ago: gone
    assert db.get_clip(cfg.db_path, rejected.id).edited_path is None
    assert freed == 6 * 1000                            # 1 + 2 + 1 + 2 files of 1000 bytes
    assert janitor.clean(cfg) == 0                      # second run: nothing left to do
