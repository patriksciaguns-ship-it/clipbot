from pathlib import Path

from clipbot import db
from clipbot.models import ClipStatus, utcnow
from clipbot.publisher import posting, publish, safety
from clipbot.publisher.errors import PermanentUploadError

from .conftest import FakeUploader, feedback_rows


def ups(fake):
    return {"youtube": fake}


async def test_posts_approved_clip(cfg, make_clip, uploader):
    clip = make_clip()
    assert await publish(clip.id, cfg, uploaders=ups(uploader)) == ClipStatus.POSTED
    stored = db.get_clip(cfg.db_path, clip.id)
    assert stored.status == ClipStatus.POSTED
    assert stored.posted_at is not None
    assert stored.platform_urls == {"youtube:main": "https://youtube.com/shorts/vid1"}


# ---------- daily cap ----------

async def test_daily_cap_blocks(cfg, make_clip, uploader):
    cfg.daily_post_cap = 2
    for _ in range(2):
        make_clip(status=ClipStatus.POSTED, posted_at=utcnow())
    clip = make_clip()
    assert await publish(clip.id, cfg, uploaders=ups(uploader)) == ClipStatus.APPROVED
    assert uploader.calls == 0
    assert db.get_clip(cfg.db_path, clip.id).status == ClipStatus.APPROVED  # retry tomorrow


async def test_below_cap_posts(cfg, make_clip, uploader):
    cfg.daily_post_cap = 2
    make_clip(status=ClipStatus.POSTED, posted_at=utcnow())
    clip = make_clip()
    assert await publish(clip.id, cfg, uploaders=ups(uploader)) == ClipStatus.POSTED
    assert uploader.calls == 1


# ---------- kill switch ----------

async def test_kill_switch_blocks_then_resumes(cfg, make_clip, uploader):
    clip = make_clip()
    Path(cfg.kill_switch_path).touch()
    assert await publish(clip.id, cfg, uploaders=ups(uploader)) == ClipStatus.APPROVED
    assert uploader.calls == 0

    Path(cfg.kill_switch_path).unlink()
    assert await publish(clip.id, cfg, uploaders=ups(uploader)) == ClipStatus.POSTED
    assert uploader.calls == 1


async def test_kill_switch_rechecked_before_each_platform(cfg, make_clip):
    cfg.enable_tiktok = True
    clip = make_clip()

    async def youtube_then_kill(c, _cfg):
        Path(cfg.kill_switch_path).touch()
        return "https://youtube.com/shorts/x"

    tiktok = FakeUploader()
    status = await publish(clip.id, cfg, uploaders={"youtube": youtube_then_kill, "tiktok": tiktok})
    assert status == ClipStatus.POSTED
    assert tiktok.calls == 0


# ---------- permission ----------

async def test_no_permission_never_posted(cfg, make_clip, uploader):
    clip = make_clip(streamer="no_permission")
    assert await publish(clip.id, cfg, uploaders=ups(uploader)) == ClipStatus.APPROVED
    assert uploader.calls == 0


async def test_unknown_streamer_never_posted(cfg, make_clip, uploader):
    clip = make_clip(streamer="random_person")
    await publish(clip.id, cfg, uploaders=ups(uploader))
    assert uploader.calls == 0
    ok, reason = safety.can_post(db.get_clip(cfg.db_path, clip.id), cfg)
    assert not ok and "unknown streamer" in reason


# ---------- dedupe / status / file ----------

async def test_already_posted_not_reuploaded(cfg, make_clip, uploader):
    clip = make_clip()
    assert await publish(clip.id, cfg, uploaders=ups(uploader)) == ClipStatus.POSTED
    db.update_status(cfg.db_path, clip.id, ClipStatus.APPROVED)  # even if status got reset
    assert await publish(clip.id, cfg, uploaders=ups(uploader)) == ClipStatus.APPROVED
    assert uploader.calls == 1


async def test_not_approved_is_blocked(cfg, make_clip, uploader):
    clip = make_clip(status=ClipStatus.PENDING_REVIEW)
    assert await publish(clip.id, cfg, uploaders=ups(uploader)) == ClipStatus.PENDING_REVIEW
    assert uploader.calls == 0


async def test_missing_file_is_blocked(cfg, make_clip, uploader):
    clip = make_clip(with_file=False)
    await publish(clip.id, cfg, uploaders=ups(uploader))
    assert uploader.calls == 0


# ---------- retries ----------

async def test_retry_then_success(cfg, make_clip):
    flaky = FakeUploader(fail_times=2)
    clip = make_clip()
    assert await publish(clip.id, cfg, uploaders=ups(flaky)) == ClipStatus.POSTED
    assert flaky.calls == 3


async def test_always_fails_marks_failed(cfg, make_clip):
    broken = FakeUploader(fail_times=99)
    clip = make_clip()
    assert await publish(clip.id, cfg, uploaders=ups(broken)) == ClipStatus.FAILED
    assert broken.calls == posting.MAX_ATTEMPTS
    assert db.get_clip(cfg.db_path, clip.id).status == ClipStatus.FAILED
    assert feedback_rows(cfg, clip.id)[0][0] == "publish_failed"


async def test_permanent_error_not_retried(cfg, make_clip):
    bad = FakeUploader(fail_times=99, error=PermanentUploadError("quota exceeded"))
    clip = make_clip()
    assert await publish(clip.id, cfg, uploaders=ups(bad)) == ClipStatus.FAILED
    assert bad.calls == 1


async def test_stub_platforms_are_skipped(cfg, make_clip, uploader):
    cfg.enable_tiktok = cfg.enable_instagram = True
    clip = make_clip()
    status = await publish(clip.id, cfg, uploaders={**posting.DEFAULT_UPLOADERS, "youtube": uploader})
    assert status == ClipStatus.POSTED
    assert set(db.get_clip(cfg.db_path, clip.id).platform_urls) == {"youtube:main"}
