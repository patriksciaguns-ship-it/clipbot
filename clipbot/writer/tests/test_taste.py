"""The writer learns from the owner's approve/reject decisions."""
from datetime import datetime, timedelta, timezone

import clipbot.writer as writer
from clipbot import db
from clipbot.models import Clip, ClipStatus
from clipbot.writer.prompt import SYSTEM_PROMPT
from clipbot.writer.taste import taste_section
from clipbot.writer.tests.test_writer import FakeClient, reply  # noqa: F401  (fixtures reuse)


_n = [0]


def _at():
    """A distinct creation time per test clip (same-streamer clips minutes apart are deduped)."""
    _n[0] += 1
    return datetime.now(timezone.utc) - timedelta(hours=_n[0])


def decided(cfg, title, decision, score=7.0, note=None, streamer="allowed_streamer"):
    clip = Clip(streamer=streamer, status=ClipStatus.POSTED if decision == "approved" else ClipStatus.REJECTED,
                title=title, virality_score=score, reason="Big jump and chat spam.", created_at=_at())
    assert db.insert_clip(cfg.db_path, clip)
    db.log_feedback(cfg.db_path, clip.id, decision, note=note)
    return clip.id


def test_no_section_until_there_are_enough_decisions(cfg):
    decided(cfg, "One", "approved")
    assert taste_section(cfg.db_path) == ""
    assert writer.system_prompt(cfg) == SYSTEM_PROMPT


def test_section_lists_posted_and_rejected_with_notes(cfg):
    decided(cfg, "Backflip on a dirt bike", "approved", 7.5)
    decided(cfg, "Truck lands a broken bridge", "approved")
    decided(cfg, "Slow talky scene", "rejected", 7.0, note="too much talking")
    decided(cfg, "Another dull one", "rejected", 6.0)
    text = taste_section(cfg.db_path)
    posted, rejected = text.split("They REJECTED these:")
    assert "Backflip on a dirt bike" in posted and "you scored 7.5" in posted
    assert "Slow talky scene" in rejected and 'Owner\'s note: "too much talking"' in rejected
    assert "Slow talky scene" not in posted


def test_latest_decision_wins(cfg):
    cid = decided(cfg, "Changed my mind", "rejected")
    db.log_feedback(cfg.db_path, cid, "approved")
    for t in ("a", "b", "c"):
        decided(cfg, t, "approved")
    text = taste_section(cfg.db_path)
    assert "Changed my mind" in text.split("They REJECTED")[0]


async def test_writer_sends_the_taste_to_claude(cfg, monkeypatch):
    for t in ("p1", "p2"):
        decided(cfg, t, "approved")
    for t in ("r1", "r2"):
        decided(cfg, t, "rejected")
    cfg.secrets.anthropic_api_key = "k"
    client = FakeClient(reply())
    monkeypatch.setattr(writer, "_client_factory", lambda **kw: client)
    clip = Clip(streamer="allowed_streamer", transcript="NO WAY", status=ClipStatus.EDITED, created_at=_at())
    assert db.insert_clip(cfg.db_path, clip)
    assert await writer.write_clip(clip.id, cfg) == ClipStatus.WRITTEN
    system = client.calls[0]["system"]
    assert system.startswith(SYSTEM_PROMPT) and '"p1"' in system and '"r2"' in system


async def test_near_miss_is_trimmed_and_listed(cfg, monkeypatch):
    cuts = []
    async def fake_cut(path, start, end):
        cuts.append((start, end))
        return True
    monkeypatch.setattr(writer.cutter, "apply_cut", fake_cut)
    cfg.thresholds.min_virality, cfg.thresholds.near_miss_min = 7, 6
    cfg.secrets.anthropic_api_key = "k"
    video = cfg.edited_dir / "x.mp4"
    video.write_bytes(b"mp4")
    client = FakeClient(reply(virality_score=6.5, cut_start=3, cut_end=18),
                        reply(virality_score=5, cut_start=3, cut_end=18))
    monkeypatch.setattr(writer, "_client_factory", lambda **kw: client)
    ids = []
    for _ in range(2):
        clip = Clip(streamer="allowed_streamer", transcript="NO WAY", status=ClipStatus.EDITED,
                    edited_path=str(video), created_at=datetime.now(timezone.utc) - timedelta(minutes=30 * len(ids)))
        assert db.insert_clip(cfg.db_path, clip)
        ids.append(clip.id)
        assert await writer.write_clip(clip.id, cfg) == ClipStatus.REJECTED
    assert cuts == [(3.0, 18.0)]                     # only the 6.5 got trimmed
    since = datetime.now(timezone.utc) - timedelta(days=1)
    assert [c.id for c in db.get_near_misses(cfg.db_path, 6, 7, since)] == [ids[0]]
    db.log_feedback(cfg.db_path, ids[0], "rejected")
    assert db.get_near_misses(cfg.db_path, 6, 7, since) == []
