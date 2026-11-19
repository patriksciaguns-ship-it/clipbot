"""Delete video files ClipBot no longer needs, so clips/ doesn't fill the disk (~3 GB/day otherwise).

Never touches clips that are still moving through the pipeline or waiting for review.
The database rows stay (they're the history/feedback); only the file paths are cleared.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

from clipbot import db
from clipbot.config import Config
from clipbot.models import ClipStatus, utcnow

log = logging.getLogger(__name__)

RAW_KEEP = timedelta(days=1)          # raw download, once the clip has been edited
DISCARDED_KEEP = timedelta(days=3)    # edited video of a rejected/failed clip
POSTED_KEEP = timedelta(days=14)      # edited video of a posted clip (it's on YouTube now)

STILL_NEEDS_RAW = {ClipStatus.DETECTED, ClipStatus.DOWNLOADED}
DISCARDED = {ClipStatus.REJECTED, ClipStatus.FAILED}


def _delete(path: str | None) -> int:
    """Delete a file, return bytes freed (0 if it was already gone)."""
    if not path:
        return 0
    p = Path(path)
    if not p.is_file():
        return 0
    size = p.stat().st_size
    p.unlink()
    return size


def clean(cfg: Config) -> int:
    """Delete old files. Returns bytes freed."""
    now = utcnow()
    freed = removed = 0
    for status in ClipStatus:
        for clip in db.get_by_status(cfg.db_path, status):
            age = now - clip.created_at
            changes = {}
            if clip.raw_path and status not in STILL_NEEDS_RAW and age > RAW_KEEP:
                freed += _delete(clip.raw_path)
                changes["raw_path"] = None
            keep = DISCARDED_KEEP if status in DISCARDED else POSTED_KEEP if status == ClipStatus.POSTED else None
            if clip.edited_path and keep is not None and age > keep:
                freed += _delete(clip.edited_path)
                changes["edited_path"] = None
            if changes:
                removed += len(changes)
                db.update_clip(cfg.db_path, clip.id, **changes)
    if removed:
        log.info("janitor: deleted %d old video files, freed %.0f MB", removed, freed / 1e6)
    return freed
