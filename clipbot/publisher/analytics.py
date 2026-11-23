"""YouTube analytics for the dashboard: channel totals and per-video stats for every channel.

Uses each channel's existing login (needs the youtube.readonly permission; a login made before
analytics existed only has upload permission, and the dashboard offers a one-click re-login).
Results are cached for CACHE_SECONDS so reloading the page doesn't burn API quota
(one refresh = ~3 quota units per channel out of 10,000 a day).
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from clipbot.config import Config, YouTubeChannel
from clipbot.publisher import youtube

log = logging.getLogger(__name__)

CACHE_SECONDS = 600
MAX_VIDEOS = 50                       # newest uploads per channel
SHORTS_ID = re.compile(r"(?:shorts/|watch\?v=|youtu\.be/)([A-Za-z0-9_-]{11})")


@dataclass
class Video:
    id: str
    title: str
    published: str                    # ISO timestamp
    privacy: str
    views: int = 0
    likes: int = 0
    comments: int = 0
    clip_id: str | None = None        # the ClipBot clip it came from, if any
    streamer: str | None = None
    score: float | None = None

    @property
    def url(self) -> str:
        return f"https://youtube.com/shorts/{self.id}"


@dataclass
class ChannelStats:
    channel: YouTubeChannel
    ok: bool
    problem: str = ""                 # why there are no stats (shown on the page)
    needs_login: bool = False         # token can upload but not read stats
    title: str = ""
    subscribers: int | None = None
    total_views: int = 0
    video_count: int = 0
    videos: list[Video] = field(default_factory=list)
    fetched_at: float = 0.0


_cache: dict[str, ChannelStats] = {}
_lock = threading.Lock()


def video_id(url: str) -> str | None:
    m = SHORTS_ID.search(url or "")
    return m.group(1) if m else None


def clip_index(clips) -> dict[str, object]:
    """YouTube video id -> the ClipBot clip that was posted as it."""
    out = {}
    for clip in clips:
        for url in clip.platform_urls.values():
            vid = video_id(url)
            if vid:
                out[vid] = clip
    return out


def _fetch_sync(channel: YouTubeChannel, by_video: dict) -> ChannelStats:
    from googleapiclient.discovery import build

    if not Path(channel.token_file).exists():
        return ChannelStats(channel, ok=False, problem="not logged in", needs_login=True)
    try:
        creds = youtube.load_credentials(channel)
    except Exception as e:
        return ChannelStats(channel, ok=False, problem=str(e), needs_login=True)
    if youtube.READ_SCOPE not in (creds.scopes or []):
        return ChannelStats(channel, ok=False, needs_login=True,
                            problem="this login can upload but can't read stats yet")

    api = build("youtube", "v3", credentials=creds, cache_discovery=False)
    items = api.channels().list(part="snippet,statistics,contentDetails", mine=True).execute().get("items", [])
    if not items:
        return ChannelStats(channel, ok=False, problem="no YouTube channel on this Google account")
    ch = items[0]
    stats = ch.get("statistics", {})
    result = ChannelStats(
        channel, ok=True, title=ch["snippet"]["title"],
        subscribers=None if stats.get("hiddenSubscriberCount") else int(stats.get("subscriberCount", 0)),
        total_views=int(stats.get("viewCount", 0)), video_count=int(stats.get("videoCount", 0)),
        fetched_at=time.time())

    uploads = ch.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    if not uploads:
        return result
    playlist = api.playlistItems().list(part="contentDetails", playlistId=uploads,
                                        maxResults=MAX_VIDEOS).execute().get("items", [])
    ids = [p["contentDetails"]["videoId"] for p in playlist]
    if not ids:
        return result
    vids = api.videos().list(part="snippet,statistics,status", id=",".join(ids)).execute().get("items", [])
    for v in vids:
        s = v.get("statistics", {})
        clip = by_video.get(v["id"])
        result.videos.append(Video(
            id=v["id"], title=v["snippet"]["title"], published=v["snippet"]["publishedAt"],
            privacy=v.get("status", {}).get("privacyStatus", "?"),
            views=int(s.get("viewCount", 0)), likes=int(s.get("likeCount", 0)),
            comments=int(s.get("commentCount", 0)),
            clip_id=getattr(clip, "id", None), streamer=getattr(clip, "streamer", None),
            score=getattr(clip, "virality_score", None)))
    result.videos.sort(key=lambda v: v.published, reverse=True)
    return result


async def channel_stats(cfg: Config, posted_clips, *, refresh: bool = False) -> list[ChannelStats]:
    """Stats for every configured channel (cached). A failing channel never breaks the others."""
    by_video = clip_index(posted_clips)
    out = []
    for channel in cfg.channels():
        cached = _cache.get(channel.name)
        if cached and cached.ok and not refresh and time.time() - cached.fetched_at < CACHE_SECONDS:
            out.append(cached)
            continue
        try:
            stats = await asyncio.to_thread(_fetch_sync, channel, by_video)
        except Exception as e:
            log.exception("analytics: could not load stats for channel %s", channel.name)
            stats = ChannelStats(channel, ok=False, problem=f"YouTube error: {e}"[:300])
        if stats.ok:
            _cache[channel.name] = stats
        out.append(stats)
    return out


# ---------- re-login from the dashboard ----------

login_state: dict[str, str] = {}      # channel name -> "waiting" | "done: ..." | "failed: ..."


def start_login(channel: YouTubeChannel) -> bool:
    """Open the Google login in this Mac's browser (background thread). False if one is running."""
    with _lock:
        if login_state.get(channel.name) == "waiting":
            return False
        login_state[channel.name] = "waiting"

    def run():
        try:
            youtube.run_auth_flow(channel)
            login_state[channel.name] = "done: logged in, stats are on"
            _cache.pop(channel.name, None)
        except BaseException as e:            # SystemExit from a missing secrets file too
            log.exception("analytics: login for %s failed", channel.name)
            login_state[channel.name] = f"failed: {e}"
    threading.Thread(target=run, name=f"yt-login-{channel.name}", daemon=True).start()
    return True
