import httpx
import pytest

from clipbot import db
from clipbot.models import ClipStatus
from clipbot.publisher import notify, queue_for_review

from .conftest import feedback_rows


@pytest.fixture
def telegram(monkeypatch):
    """Capture Telegram requests instead of sending them."""
    sent = []

    def handler(request: httpx.Request):
        sent.append(request)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(notify, "_make_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return sent


async def test_written_goes_to_pending(cfg, make_clip, telegram):
    clip = make_clip(status=ClipStatus.WRITTEN)
    assert await queue_for_review(clip.id, cfg) == ClipStatus.PENDING_REVIEW
    assert db.get_clip(cfg.db_path, clip.id).status == ClipStatus.PENDING_REVIEW
    assert telegram == []  # no token configured


async def test_wrong_status_returns_failed_and_leaves_clip(cfg, make_clip, telegram):
    clip = make_clip(status=ClipStatus.EDITED)
    assert await queue_for_review(clip.id, cfg) == ClipStatus.FAILED
    assert db.get_clip(cfg.db_path, clip.id).status == ClipStatus.EDITED


async def test_missing_clip_returns_failed(cfg):
    assert await queue_for_review("nope", cfg) == ClipStatus.FAILED


async def test_telegram_sent_when_configured(cfg, make_clip, telegram):
    cfg.secrets.telegram_bot_token = "123:abc"
    cfg.secrets.telegram_chat_id = "42"
    clip = make_clip(status=ClipStatus.WRITTEN, title="Insane clutch")
    await queue_for_review(clip.id, cfg)
    assert len(telegram) == 1
    body = telegram[0].content.decode()
    assert "chat_id=42" in body and "Insane+clutch" in body and "allowed_streamer" in body


async def test_telegram_needs_chat_id_too(cfg, make_clip, telegram):
    cfg.secrets.telegram_bot_token = "123:abc"
    clip = make_clip(status=ClipStatus.WRITTEN)
    await queue_for_review(clip.id, cfg)
    assert telegram == []


async def test_telegram_failure_is_not_fatal(cfg, make_clip, monkeypatch):
    cfg.secrets.telegram_bot_token, cfg.secrets.telegram_chat_id = "t", "c"
    monkeypatch.setattr(notify, "_make_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500))))
    clip = make_clip(status=ClipStatus.WRITTEN)
    assert await queue_for_review(clip.id, cfg) == ClipStatus.PENDING_REVIEW


async def test_auto_post_publishes_when_safe(cfg, make_clip, uploader, telegram):
    cfg.auto_post = True
    clip = make_clip(status=ClipStatus.WRITTEN)
    assert await queue_for_review(clip.id, cfg, uploaders={"youtube": uploader}) == ClipStatus.POSTED
    assert uploader.calls == 1
    assert feedback_rows(cfg, clip.id) == [("auto_approved", None)]


async def test_auto_post_never_posts_without_permission(cfg, make_clip, uploader, telegram):
    cfg.auto_post = True
    for streamer in ("no_permission", "unknown_streamer"):
        clip = make_clip(status=ClipStatus.WRITTEN, streamer=streamer)
        assert await queue_for_review(clip.id, cfg, uploaders={"youtube": uploader}) == ClipStatus.PENDING_REVIEW
    assert uploader.calls == 0


async def test_auto_post_respects_kill_switch(cfg, make_clip, uploader, telegram):
    cfg.auto_post = True
    open(cfg.kill_switch_path, "w").close()
    clip = make_clip(status=ClipStatus.WRITTEN)
    assert await queue_for_review(clip.id, cfg, uploaders={"youtube": uploader}) == ClipStatus.PENDING_REVIEW
    assert uploader.calls == 0
