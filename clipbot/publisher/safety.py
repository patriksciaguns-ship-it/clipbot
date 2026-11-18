"""Pure safety checks. Every post goes through `can_post` first. No network, no side effects."""
from __future__ import annotations

from datetime import datetime, time, timezone
from pathlib import Path

from clipbot import db
from clipbot.config import Config, YouTubeChannel
from clipbot.models import Clip, ClipStatus, utcnow


def start_of_today_utc() -> datetime:
    return datetime.combine(utcnow().date(), time.min, tzinfo=timezone.utc)


def posts_today(cfg: Config) -> int:
    return db.count_posted_since(cfg.db_path, start_of_today_utc())


def youtube_key(channel: YouTubeChannel) -> str:
    """Key under which a clip's URL is stored in platform_urls, e.g. 'youtube:main'."""
    return f"youtube:{channel.name}"


def posts_today_on(cfg: Config, channel: YouTubeChannel) -> int:
    key = youtube_key(channel)
    # Clips posted before multi-channel support used the bare "youtube" key; they belong to the first channel.
    legacy = channel.name == cfg.channels()[0].name
    return sum(1 for c in db.get_posted_since(cfg.db_path, start_of_today_utc())
               if key in c.platform_urls or (legacy and "youtube" in c.platform_urls))


def has_permission(clip: Clip, cfg: Config) -> bool:
    streamer = cfg.streamer(clip.streamer)
    return streamer is not None and streamer.permission is True


def can_post(clip: Clip | None, cfg: Config, *, require_approved: bool = True) -> tuple[bool, str]:
    """Return (ok, reason). `reason` explains the block, or is "ok".

    `require_approved=False` is only used by the auto_post path, which approves the clip itself.
    """
    if clip is None:
        return False, "clip not found"
    if cfg.kill_switch_on():
        return False, f"kill switch is ON ({cfg.kill_switch_path} exists)"
    if cfg.streamer(clip.streamer) is None:
        return False, f"unknown streamer '{clip.streamer}' (not in config.yaml)"
    if not has_permission(clip, cfg):
        return False, f"no permission from streamer '{clip.streamer}'"
    if clip.status == ClipStatus.POSTED or clip.posted_at or clip.platform_urls:
        return False, "already posted"
    if require_approved and clip.status != ClipStatus.APPROVED:
        return False, f"status is '{clip.status.value}', not 'approved'"
    if not clip.edited_path or not Path(clip.edited_path).is_file():
        return False, f"edited video file is missing ({clip.edited_path})"
    count = posts_today(cfg)
    if count >= cfg.daily_post_cap:
        return False, f"daily cap reached ({count}/{cfg.daily_post_cap} posted today)"
    if cfg.enable_youtube:
        channel = cfg.channel_for(clip.streamer)
        if channel is None:
            return False, f"no YouTube channel set up for '{clip.streamer}' (add them to youtube_channels)"
        if not Path(channel.token_file).exists():
            return False, (f"channel '{channel.name}' isn't logged in yet; run: "
                           f"python -m clipbot.publisher.youtube --auth --channel {channel.name}")
        on_channel = posts_today_on(cfg, channel)
        if on_channel >= channel.daily_cap:
            return False, f"channel '{channel.name}' daily cap reached ({on_channel}/{channel.daily_cap})"
    return True, "ok"
