"""Publish an approved clip to every enabled platform, with safety checks and retries."""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable

from clipbot import db
from clipbot.config import Config
from clipbot.models import Clip, ClipStatus, utcnow
from clipbot.publisher import notify, safety, stubs
from clipbot.publisher.errors import PermanentUploadError

log = logging.getLogger(__name__)

# An uploader takes a clip and returns its public URL. Tests pass fake ones.
Uploader = Callable[[Clip, Config], Awaitable[str]]

MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 5      # waits 5s, then 10s between attempts


async def _youtube_upload(clip: Clip, cfg: Config) -> str:
    # Imported here so `python -m clipbot.publisher.youtube --auth` runs without a double import.
    from clipbot.publisher import youtube
    return await youtube.upload(clip, cfg)


DEFAULT_UPLOADERS: dict[str, Uploader] = {
    "youtube": _youtube_upload,
    "tiktok": stubs.upload_tiktok,
    "instagram": stubs.upload_instagram,
}

# Clip ids being uploaded right now, so a double-tap on Approve can't upload twice.
_in_flight: set[str] = set()


def _platform_key(name: str, clip: Clip, cfg: Config) -> str:
    """platform_urls key: 'youtube:<channel>' for YouTube so per-channel caps can be counted."""
    if name == "youtube":
        channel = cfg.channel_for(clip.streamer)
        if channel is not None:
            return safety.youtube_key(channel)
    return name


def enabled_platforms(cfg: Config) -> list[str]:
    flags = {"youtube": cfg.enable_youtube, "tiktok": cfg.enable_tiktok, "instagram": cfg.enable_instagram}
    return [name for name, on in flags.items() if on]


async def _upload_with_retry(name: str, uploader: Uploader, clip: Clip, cfg: Config) -> str:
    """Retry transient errors with exponential backoff. Permanent errors raise straight away."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            return await uploader(clip, cfg)
        except (PermanentUploadError, NotImplementedError):
            raise
        except Exception as e:
            if attempt == MAX_ATTEMPTS:
                raise
            delay = RETRY_BASE_SECONDS * 2 ** (attempt - 1)
            log.warning("%s upload of %s failed (attempt %d/%d): %s; retrying in %ss",
                        name, clip.id, attempt, MAX_ATTEMPTS, e, delay)
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


async def publish(clip_id: str, cfg: Config, *, uploaders: dict[str, Uploader] | None = None) -> ClipStatus:
    """Upload an APPROVED clip. Returns the clip's status afterwards.

    Blocked by safety (kill switch, daily cap, ...) -> status is left unchanged so it can be
    retried later. All platforms failed -> FAILED. At least one platform worked -> POSTED.
    """
    if clip_id in _in_flight:
        log.info("clip %s is already being published, skipping", clip_id)
        return ClipStatus.APPROVED
    _in_flight.add(clip_id)
    try:
        return await _publish(clip_id, cfg, uploaders or DEFAULT_UPLOADERS)
    except Exception:
        log.exception("unexpected error publishing clip %s", clip_id)
        db.update_status(cfg.db_path, clip_id, ClipStatus.FAILED)
        return ClipStatus.FAILED
    finally:
        _in_flight.discard(clip_id)


async def _publish(clip_id: str, cfg: Config, uploaders: dict[str, Uploader]) -> ClipStatus:
    clip = db.get_clip(cfg.db_path, clip_id)
    ok, reason = safety.can_post(clip, cfg)
    if not ok:
        log.warning("not publishing clip %s: %s", clip_id, reason)
        return clip.status if clip else ClipStatus.FAILED

    urls: dict[str, str] = {}
    errors: list[str] = []
    for name in enabled_platforms(cfg):
        if cfg.kill_switch_on():
            log.warning("kill switch turned ON mid-publish; stopping before %s upload of %s", name, clip_id)
            break
        uploader = uploaders.get(name)
        if uploader is None:
            log.warning("no uploader for platform %s, skipping", name)
            continue
        key = _platform_key(name, clip, cfg)
        try:
            urls[key] = await _upload_with_retry(name, uploader, clip, cfg)
            log.info("clip %s posted to %s: %s", clip_id, key, urls[key])
        except NotImplementedError as e:
            log.warning("skipping %s: %s", name, e)
        except Exception as e:
            log.error("%s upload of clip %s failed: %s", name, clip_id, e)
            errors.append(f"{name}: {e}")

    if urls:
        db.update_status(cfg.db_path, clip_id, ClipStatus.POSTED, posted_at=utcnow(), platform_urls=urls)
        return ClipStatus.POSTED
    if errors:
        note = "; ".join(errors)[:500]
        log.error("clip %s FAILED: %s", clip_id, note)
        db.update_status(cfg.db_path, clip_id, ClipStatus.FAILED)
        db.log_feedback(cfg.db_path, clip_id, "publish_failed", note=note)
        return ClipStatus.FAILED
    log.warning("clip %s not posted anywhere (no platform uploaded it); left as approved", clip_id)
    return clip.status


async def queue_for_review(clip_id: str, cfg: Config, *,
                           uploaders: dict[str, Uploader] | None = None) -> ClipStatus:
    """WRITTEN -> PENDING_REVIEW, ping Telegram, and auto-post if enabled and safe."""
    clip = db.get_clip(cfg.db_path, clip_id)
    if clip is None:
        log.error("queue_for_review: clip %s not found", clip_id)
        return ClipStatus.FAILED
    if clip.status != ClipStatus.WRITTEN:
        log.error("queue_for_review: clip %s has status %s, expected written; not touching it",
                  clip_id, clip.status.value)
        return ClipStatus.FAILED

    db.update_status(cfg.db_path, clip_id, ClipStatus.PENDING_REVIEW)
    clip.status = ClipStatus.PENDING_REVIEW
    await notify.send_telegram(notify.review_message(clip), cfg)

    if not cfg.auto_post:
        return ClipStatus.PENDING_REVIEW
    ok, reason = safety.can_post(clip, cfg, require_approved=False)
    if not ok:
        log.info("auto_post: leaving clip %s for review: %s", clip_id, reason)
        return ClipStatus.PENDING_REVIEW
    db.update_status(cfg.db_path, clip_id, ClipStatus.APPROVED)
    db.log_feedback(cfg.db_path, clip_id, "auto_approved")
    return await publish(clip_id, cfg, uploaders=uploaders)
