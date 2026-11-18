"""Shared data model. Every module talks in terms of `Clip` and `ClipStatus`."""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


class ClipStatus(str, Enum):
    DETECTED = "detected"            # spike found, Twitch clip requested
    DOWNLOADED = "downloaded"        # raw mp4 in clips/raw/       -> editor picks up
    EDITED = "edited"                # vertical mp4 in clips/edited/ -> writer picks up
    WRITTEN = "written"              # title/caption/score set     -> publisher queues it
    PENDING_REVIEW = "pending_review"  # visible in the dashboard
    APPROVED = "approved"            # human said yes, upload in progress
    POSTED = "posted"
    REJECTED = "rejected"
    FAILED = "failed"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex[:12]


@dataclass
class Clip:
    streamer: str
    id: str = field(default_factory=new_id)
    twitch_clip_id: str | None = None
    source_url: str | None = None
    raw_path: str | None = None
    edited_path: str | None = None
    transcript: str | None = None
    spike_score: float = 0.0
    chat_sample: list[str] = field(default_factory=list)
    title: str | None = None
    caption: str | None = None
    hashtags: list[str] = field(default_factory=list)
    virality_score: float | None = None
    reason: str | None = None
    status: ClipStatus = ClipStatus.DETECTED
    created_at: datetime = field(default_factory=utcnow)
    posted_at: datetime | None = None
    platform_urls: dict[str, str] = field(default_factory=dict)  # {"youtube": "https://..."}
