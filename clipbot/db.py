"""SQLite helpers. The `status` column is the only way pipeline stages talk to each other.

Plain sqlite3, one short-lived connection per call. Simple and safe enough for one process.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from clipbot.models import Clip, ClipStatus

log = logging.getLogger(__name__)

DEDUPE_WINDOW_SECONDS = 45

_JSON_FIELDS = {"chat_sample", "hashtags", "platform_urls"}
_DATE_FIELDS = {"created_at", "posted_at"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY,
    streamer TEXT NOT NULL,
    twitch_clip_id TEXT,
    source_url TEXT,
    raw_path TEXT,
    edited_path TEXT,
    transcript TEXT,
    spike_score REAL DEFAULT 0,
    chat_sample TEXT DEFAULT '[]',
    title TEXT,
    caption TEXT,
    hashtags TEXT DEFAULT '[]',
    virality_score REAL,
    reason TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    posted_at TEXT,
    platform_urls TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_clips_status ON clips(status);
CREATE INDEX IF NOT EXISTS idx_clips_streamer_created ON clips(streamer, created_at);

-- Every human decision (and later, view counts) so thresholds can be tuned from real data.
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id TEXT NOT NULL REFERENCES clips(id),
    decision TEXT NOT NULL,          -- approved | rejected | views
    value REAL,                      -- e.g. view count when decision='views'
    note TEXT,
    created_at TEXT NOT NULL
);
"""


@contextmanager
def connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: str | Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.executescript(SCHEMA)


# ---------- (de)serialisation ----------

def _to_db(name: str, value):
    if value is None:
        return None
    if name in _JSON_FIELDS:
        return json.dumps(value)
    if name in _DATE_FIELDS:
        return value.isoformat()
    if name == "status":
        return ClipStatus(value).value
    return value


def _from_row(row: sqlite3.Row) -> Clip:
    data = {k: row[k] for k in row.keys() if k in Clip.__dataclass_fields__}
    for k in _JSON_FIELDS:
        data[k] = json.loads(data[k]) if data[k] else ([] if k != "platform_urls" else {})
    for k in _DATE_FIELDS:
        data[k] = datetime.fromisoformat(data[k]) if data[k] else None
    data["status"] = ClipStatus(data["status"])
    return Clip(**data)


# ---------- queries ----------

def is_duplicate(db_path: str | Path, clip: Clip) -> bool:
    """Duplicate = same twitch_clip_id already stored, OR another clip from the same
    streamer created within DEDUPE_WINDOW_SECONDS of this one. Clips cut from an uploaded video
    (source_url upload://...) only dedupe by id: one upload gives many clips at the same moment."""
    lo = (clip.created_at - timedelta(seconds=DEDUPE_WINDOW_SECONDS)).isoformat()
    hi = (clip.created_at + timedelta(seconds=DEDUPE_WINDOW_SECONDS)).isoformat()
    with connect(db_path) as conn:
        if clip.twitch_clip_id:
            row = conn.execute(
                "SELECT 1 FROM clips WHERE twitch_clip_id = ? AND streamer = ?",
                (clip.twitch_clip_id, clip.streamer),
            ).fetchone()
            if row:
                return True
        if (clip.source_url or "").startswith("upload://"):
            return False
        row = conn.execute(
            "SELECT 1 FROM clips WHERE streamer = ? AND id != ? AND created_at BETWEEN ? AND ? "
            "AND COALESCE(source_url, '') NOT LIKE 'upload://%'",
            (clip.streamer, clip.id, lo, hi),
        ).fetchone()
        return row is not None


def insert_clip(db_path: str | Path, clip: Clip) -> bool:
    """Insert unless it's a duplicate. Returns True if inserted."""
    if is_duplicate(db_path, clip):
        log.info("dedupe: skipping clip for %s (twitch_clip_id=%s)", clip.streamer, clip.twitch_clip_id)
        return False
    fields = Clip.__dataclass_fields__.keys()
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    values = [_to_db(f, getattr(clip, f)) for f in fields]
    with connect(db_path) as conn:
        conn.execute(f"INSERT INTO clips ({cols}) VALUES ({marks})", values)
    log.info("inserted clip %s for %s", clip.id, clip.streamer)
    return True


def update_clip(db_path: str | Path, clip_id: str, **fields) -> None:
    """Update any Clip fields, e.g. update_clip(db, id, title="...", virality_score=7)."""
    if not fields:
        return
    bad = set(fields) - set(Clip.__dataclass_fields__)
    if bad:
        raise ValueError(f"unknown clip fields: {bad}")
    sets = ", ".join(f"{k} = ?" for k in fields)
    values = [_to_db(k, v) for k, v in fields.items()]
    with connect(db_path) as conn:
        conn.execute(f"UPDATE clips SET {sets} WHERE id = ?", [*values, clip_id])


def update_status(db_path: str | Path, clip_id: str, status: ClipStatus, **fields) -> None:
    update_clip(db_path, clip_id, status=status, **fields)
    log.info("clip %s -> %s", clip_id, ClipStatus(status).value)


def get_clip(db_path: str | Path, clip_id: str) -> Clip | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
    return _from_row(row) if row else None


def get_by_status(db_path: str | Path, status: ClipStatus, order_by: str = "created_at") -> list[Clip]:
    allowed = {"created_at", "virality_score DESC", "spike_score DESC"}
    if order_by not in allowed:
        raise ValueError(f"order_by must be one of {allowed}")
    with connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM clips WHERE status = ? ORDER BY {order_by}", (ClipStatus(status).value,)
        ).fetchall()
    return [_from_row(r) for r in rows]


def get_uploaded(db_path: str | Path, limit: int = 60) -> list[Clip]:
    """Newest clips made from dashboard uploads and links (source_url upload://...)."""
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM clips WHERE source_url LIKE 'upload://%' "
                            "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [_from_row(r) for r in rows]


def count_posted_since(db_path: str | Path, since: datetime) -> int:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM clips WHERE status = ? AND posted_at >= ?",
            (ClipStatus.POSTED.value, since.isoformat()),
        ).fetchone()
    return row[0]


def get_posted_since(db_path: str | Path, since: datetime) -> list[Clip]:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM clips WHERE status = ? AND posted_at >= ?",
            (ClipStatus.POSTED.value, since.isoformat()),
        ).fetchall()
    return [_from_row(r) for r in rows]


def log_feedback(db_path: str | Path, clip_id: str, decision: str, value: float | None = None,
                 note: str | None = None) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO feedback (clip_id, decision, value, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (clip_id, decision, value, note, datetime.now(timezone.utc).isoformat()),
        )


def get_near_misses(db_path: str | Path, low: float, high: float, since: datetime) -> list[Clip]:
    """Clips the writer rejected only for scoring a bit under the bar (low <= score < high):
    not spoilers, not already rejected by you, video still on disk. Best first."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM clips WHERE status = ? AND virality_score >= ? AND virality_score < ? "
            "AND created_at >= ? AND edited_path IS NOT NULL AND COALESCE(reason, '') NOT LIKE 'spoiler:%' "
            "AND id NOT IN (SELECT clip_id FROM feedback WHERE decision IN ('rejected', 'rescued')) "
            "ORDER BY virality_score DESC, created_at DESC",
            (ClipStatus.REJECTED.value, low, high, since.isoformat()),
        ).fetchall()
    return [_from_row(r) for r in rows if Path(r["edited_path"]).is_file()]


def get_decisions(db_path: str | Path, decision: str, limit: int) -> list[tuple[Clip, str | None]]:
    """Your newest approve/reject decisions (latest one per clip) with the clip and your note."""
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT c.*, f.note AS fb_note FROM feedback f JOIN clips c ON c.id = f.clip_id "
            "WHERE f.id IN (SELECT MAX(id) FROM feedback WHERE decision IN ('approved', 'rejected') "
            "               GROUP BY clip_id) "
            "AND f.decision = ? AND c.title IS NOT NULL ORDER BY f.id DESC LIMIT ?",
            (decision, limit),
        ).fetchall()
    return [(_from_row(r), r["fb_note"]) for r in rows]


def get_created_since(db_path: str | Path, since: datetime) -> list[Clip]:
    with connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM clips WHERE created_at >= ? ORDER BY created_at",
                            (since.isoformat(),)).fetchall()
    return [_from_row(r) for r in rows]


def latest_feedback_value(db_path: str | Path, clip_id: str, decision: str) -> float | None:
    with connect(db_path) as conn:
        row = conn.execute("SELECT value FROM feedback WHERE clip_id = ? AND decision = ? "
                           "ORDER BY id DESC LIMIT 1", (clip_id, decision)).fetchone()
    return row[0] if row else None
