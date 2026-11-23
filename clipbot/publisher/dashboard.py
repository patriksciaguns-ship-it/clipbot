"""Review dashboard: a phone-friendly page to watch, edit, approve or reject clips.

Plain FastAPI + HTML strings. Every piece of clip text is passed through `esc()` (html.escape)
because titles/captions come from an LLM and chat.
"""
from __future__ import annotations

import html
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from clipbot import db, uploads
from clipbot.editor import facecam
from clipbot.config import Config
from clipbot.models import Clip, ClipStatus
from clipbot.publisher import analytics, safety
from clipbot.publisher.posting import Uploader, publish

log = logging.getLogger(__name__)

TITLE_MAX = 60
CAPTION_MAX = 2000
RECENT_LIMIT = 10
NEAR_MISS_DAYS = 3        # the janitor deletes a rejected clip's video after 3 days
# Clips the Approve button works on. APPROVED/FAILED = "retry publishing".
APPROVABLE = {ClipStatus.PENDING_REVIEW, ClipStatus.APPROVED, ClipStatus.FAILED}


def esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def create_app(cfg: Config, *, uploaders: dict[str, Uploader] | None = None) -> FastAPI:
    """Build the dashboard app. `uploaders` lets tests (and --fixtures) swap in fake uploads."""
    db.init_db(cfg.db_path)
    app = FastAPI(title="ClipBot review")

    def get_or_404(clip_id: str) -> Clip:
        clip = db.get_clip(cfg.db_path, clip_id)
        if clip is None:
            raise HTTPException(404, "clip not found")
        return clip

    def back(msg: str, view: str = "") -> RedirectResponse:
        """Go back to the page the button was on: a channel page or the All page."""
        page = ("/make" if view == MAKE else "/near" if view == NEAR
                else f"/c/{quote(view)}" if view and cfg.channel(view) else "/")
        return RedirectResponse(f"{page}?msg={quote(msg)}", status_code=303)

    def save_edits(clip_id: str, title: str | None, caption: str | None) -> None:
        fields = {}
        if title is not None and title.strip():
            fields["title"] = title.strip()[:TITLE_MAX]
        if caption is not None:
            fields["caption"] = caption.strip()[:CAPTION_MAX]
        db.update_clip(cfg.db_path, clip_id, **fields)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/", response_class=HTMLResponse)
    def index(msg: str = ""):
        return render_page(cfg, msg)

    @app.get("/make", response_class=HTMLResponse)
    def make_page(msg: str = ""):
        return render_make_page(cfg, msg)

    @app.get("/c/{channel}", response_class=HTMLResponse)
    def channel_page(channel: str, msg: str = ""):
        if cfg.channel(channel) is None:
            raise HTTPException(404, f"no channel '{channel}' in config.yaml")
        return render_page(cfg, msg, view=channel)

    @app.get("/media/{clip_id}")
    def media(clip_id: str):
        return FileResponse(_video_path(get_or_404(clip_id)), media_type="video/mp4")

    @app.get("/download/{clip_id}")
    def download(clip_id: str):
        clip = get_or_404(clip_id)
        return FileResponse(_video_path(clip), media_type="video/mp4", filename=f"clipbot_{clip.id}.mp4")

    @app.post("/clips/{clip_id}/save")
    def save(clip_id: str, title: str = Form(None), caption: str = Form(None), view: str = Form("")):
        get_or_404(clip_id)
        save_edits(clip_id, title, caption)
        return back("Saved", view)

    @app.post("/clips/{clip_id}/approve")
    def approve(clip_id: str, background: BackgroundTasks,
                title: str = Form(None), caption: str = Form(None), view: str = Form("")):
        clip = get_or_404(clip_id)
        if not safety.has_permission(clip, cfg):
            log.warning("refused approve of %s: no permission from %s", clip_id, clip.streamer)
            raise HTTPException(400, f"No permission to post clips from '{clip.streamer}'")
        if clip.status not in APPROVABLE:
            raise HTTPException(409, f"Clip is '{clip.status.value}', can't approve it")

        save_edits(clip_id, title, caption)
        if clip.status != ClipStatus.APPROVED:
            db.log_feedback(cfg.db_path, clip_id, "approved")
        db.update_status(cfg.db_path, clip_id, ClipStatus.APPROVED)

        ok, reason = safety.can_post(db.get_clip(cfg.db_path, clip_id), cfg)
        if not ok:
            return back(f"Approved, but not posting yet: {reason}", view)
        background.add_task(publish, clip_id, cfg, uploaders=uploaders)
        return back("Approved. Uploading now...", view)

    @app.post("/upload")
    async def upload(video: UploadFile = File(...), streamer: str = Form(...), view: str = Form("")):
        """Drop a video: it's saved, then ClipBot finds the best moments in the background."""
        s = cfg.streamer(streamer)
        if s is None or s.permission is not True:
            raise HTTPException(400, f"Pick a streamer from the list (got '{streamer}')")
        name = Path(video.filename or "video.mp4").name
        ext = Path(name).suffix.lower()
        if ext not in uploads.VIDEO_TYPES:
            raise HTTPException(400, f"Not a video file: {name} (use {', '.join(sorted(uploads.VIDEO_TYPES))})")
        job_id = uploads.new_job(name, s.twitch_login)
        dest = Path(cfg.clips_dir) / "uploads" / f"{job_id}{ext}"   # our own name, never the user's
        dest.parent.mkdir(parents=True, exist_ok=True)
        size = 0
        with dest.open("wb") as out:
            while chunk := await video.read(1 << 20):
                out.write(chunk)
                size += len(chunk)
        log.info("upload %s: saved %s (%.0f MB) for %s", job_id, name, size / 1e6, s.twitch_login)
        uploads.start(cfg, dest, s.twitch_login, job_id)
        return back(f"Got {name}. Finding the best moments: clips show up here when they're ready.", view)

    @app.post("/upload-links")
    async def upload_links(links: str = Form(...), streamer: str = Form(""), view: str = Form("")):
        """Paste Twitch VOD / YouTube links (one per line): each is downloaded and clipped in turn.
        async on purpose: starting the background jobs needs the server's event loop. A bad link
        is skipped and reported; it never stops the other links."""
        s = None
        if streamer:
            s = cfg.streamer(streamer)
            if s is None or s.permission is not True:
                raise HTTPException(400, f"Pick a streamer from the list (got '{streamer}')")
        urls = [u for u in links.split() if u.strip()]
        if not urls:
            raise HTTPException(400, "Paste at least one link")
        if len(urls) > uploads.MAX_LINKS:
            raise HTTPException(400, f"At most {uploads.MAX_LINKS} links at once (got {len(urls)})")
        busy = {j["name"] for j in uploads.jobs.values() if not j["done"]}
        started, skipped = 0, []
        for raw in urls:
            try:
                url = uploads.check_link(raw)
            except ValueError as e:
                log.warning("upload: skipping link: %s", e)
                skipped.append(f"{raw[:60]} (not a Twitch/YouTube link)")
                continue
            if url in busy:
                skipped.append(f"{url} (already in the list)")
                continue
            busy.add(url)
            job_id = uploads.new_job(url, s.twitch_login if s else "?")
            log.info("upload %s: link %s for %s", job_id, url, s.twitch_login if s else "(auto)")
            try:
                uploads.start_link(cfg, url, s.twitch_login if s else None, job_id)
                started += 1
            except Exception as e:                  # never lose the rest of the batch to one link
                log.exception("upload %s: could not start %s", job_id, url)
                uploads.jobs.get(job_id, {}).update(state=f"failed: {e}", done=True)
                skipped.append(f"{url} ({e})")
        msg = f"Got {started} link{'s' if started != 1 else ''}. They're done one at a time: reload to see progress."
        if skipped:
            msg += f" Skipped {len(skipped)}: " + "; ".join(skipped)
        return back(msg, view)

    @app.get("/near", response_class=HTMLResponse)
    def near_page(msg: str = ""):
        return render_near_page(cfg, msg)

    @app.post("/clips/{clip_id}/rescue")
    def rescue(clip_id: str, title: str = Form(None), caption: str = Form(None)):
        """A near miss you like: move it into the normal review queue."""
        clip = get_or_404(clip_id)
        if clip.status != ClipStatus.REJECTED:
            raise HTTPException(409, f"Clip is '{clip.status.value}', only near misses can be rescued")
        if not safety.has_permission(clip, cfg):
            raise HTTPException(400, f"No permission to post clips from '{clip.streamer}'")
        save_edits(clip_id, title, caption)
        db.log_feedback(cfg.db_path, clip_id, "rescued")
        db.update_status(cfg.db_path, clip_id, ClipStatus.PENDING_REVIEW)
        return back("Moved to the review queue: approve it there to post it", NEAR)

    @app.get("/report", response_class=HTMLResponse)
    def report_page(hours: int = 12):
        return render_report_page(cfg, max(1, min(hours, 24 * 14)))

    @app.get("/analytics", response_class=HTMLResponse)
    async def analytics_page(msg: str = "", refresh: int = 0):
        posted = db.get_by_status(cfg.db_path, ClipStatus.POSTED)
        stats = await analytics.channel_stats(cfg, posted, refresh=bool(refresh))
        return render_analytics_page(cfg, stats, msg)

    @app.post("/analytics/login/{channel}")
    def analytics_login(channel: str):
        ch = cfg.channel(channel)
        if ch is None:
            raise HTTPException(404, f"no channel '{channel}' in config.yaml")
        started = analytics.start_login(ch)
        msg = ("A Google login opened in this Mac's browser: pick the account AND the channel "
               f"'{ch.label}' posts to, allow access, then come back and reload." if started
               else "A login for this channel is already open in the browser.")
        return RedirectResponse(f"/analytics?msg={quote(msg)}", status_code=303)

    @app.post("/clips/{clip_id}/reject")
    def reject(clip_id: str, note: str = Form(None), view: str = Form("")):
        clip = get_or_404(clip_id)
        if clip.status == ClipStatus.POSTED:
            raise HTTPException(409, "Clip is already posted")
        note = (note or "").strip()[:500] or None
        db.update_status(cfg.db_path, clip_id, ClipStatus.REJECTED)
        db.log_feedback(cfg.db_path, clip_id, "rejected", note=note)
        return back("Rejected", view)

    return app


def _video_path(clip: Clip) -> Path:
    """Only ever serve the clip's own edited file."""
    if not clip.edited_path or not Path(clip.edited_path).is_file():
        raise HTTPException(404, "video file not found")
    return Path(clip.edited_path)


# ---------- HTML ----------

def _route(clip: Clip, cfg: Config) -> str | None:
    """Name of the YouTube channel this clip goes to (None if no channel takes its streamer)."""
    channel = cfg.channel_for(clip.streamer)
    return channel.name if channel else None


def render_page(cfg: Config, msg: str = "", view: str | None = None) -> str:
    """The All page (view=None) or one channel's page (view=channel name)."""
    def mine(clips: list[Clip]) -> list[Clip]:
        return clips if view is None else [c for c in clips if _route(c, cfg) == view]

    all_pending = db.get_by_status(cfg.db_path, ClipStatus.PENDING_REVIEW, order_by="virality_score DESC")
    pending = mine(all_pending)
    waiting = mine(db.get_by_status(cfg.db_path, ClipStatus.APPROVED))
    recent = sorted(
        mine([c for s in (ClipStatus.POSTED, ClipStatus.REJECTED, ClipStatus.FAILED)
              for c in db.get_by_status(cfg.db_path, s)]),
        key=lambda c: c.posted_at or c.created_at, reverse=True,
    )[:RECENT_LIMIT]

    parts = [_tabs(cfg, view, all_pending), _banners(cfg, msg, view)]
    busy = sum(1 for j in uploads.jobs.values() if not j["done"])
    if busy:
        parts.append(f'<a class="banner info" href="/make">Making clips from {busy} '
                     f'video{"s" if busy != 1 else ""}/link{"s" if busy != 1 else ""}: see progress</a>')
    parts.append(f"<h2>Review queue ({len(pending)})</h2>")
    parts += [_card(c, cfg, view) for c in pending] or ['<p class="muted">Nothing to review. Nice.</p>']
    if waiting:
        parts.append(f"<h2>Approved, waiting to post ({len(waiting)})</h2>")
        parts += [_waiting_row(c, cfg, view) for c in waiting]
    if recent:
        parts.append("<h2>Recent</h2>")
        parts += [_recent_row(c) for c in recent]
    heading = "ClipBot review" if view is None else f"ClipBot · {esc(cfg.channel(view).label)}"
    return PAGE.replace("{{HEADING}}", heading).replace("{{BODY}}", "\n".join(parts))


def _tabs(cfg: Config, view: str | None, all_pending: list[Clip]) -> str:
    """Tabs: All + one per YouTube channel (with clips waiting for review) + Make clips."""
    tabs = [f'<a class="tab{" on" if view is None else ""}" href="/">'
            f'{"All" if len(cfg.channels()) > 1 else "Review"} ({len(all_pending)})</a>']
    if cfg.enable_youtube and len(cfg.channels()) > 1:
        for ch in cfg.channels():
            n = sum(1 for c in all_pending if _route(c, cfg) == ch.name)
            on = " on" if view == ch.name else ""
            tabs.append(f'<a class="tab{on}" href="/c/{esc(ch.name)}">{esc(ch.label)} ({n})</a>')
    near = len(_near_misses(cfg))
    tabs.append(f'<a class="tab{" on" if view == NEAR else ""}" href="/near">Near misses ({near})</a>')
    busy = sum(1 for j in uploads.jobs.values() if not j["done"])
    tabs.append(f'<a class="tab{" on" if view == MAKE else ""}" href="/make">'
                f'Make clips{f" ({busy})" if busy else ""}</a>')
    tabs.append(f'<a class="tab{" on" if view == REPORT else ""}" href="/report">Report</a>')
    tabs.append(f'<a class="tab{" on" if view == STATS else ""}" href="/analytics">Analytics</a>')
    return f'<nav class="tabs">{"".join(tabs)}</nav>'


def _banners(cfg: Config, msg: str, view: str | None = None) -> str:
    out = []
    if msg:
        out.append(f'<div class="banner info">{esc(msg)}</div>')
    if cfg.kill_switch_on():
        out.append(f'<div class="banner bad">KILL SWITCH ON: nothing will be posted. '
                   f'Delete <code>{esc(cfg.kill_switch_path)}</code> to resume.</div>')
    auto = "ON (safe clips post without review)" if cfg.auto_post else "OFF"
    count = safety.posts_today(cfg)
    cap_class = "bad" if count >= cfg.daily_post_cap else "ok"
    pills = [f'<span class="pill">Auto-post: {auto}</span>',
             f'<span class="pill {cap_class}">Posted today (all): {count}/{cfg.daily_post_cap}</span>']
    if cfg.enable_youtube:
        for ch in cfg.channels():
            if view is not None and ch.name != view:
                continue
            n = safety.posts_today_on(cfg, ch)
            cls = "bad" if n >= ch.daily_cap or not Path(ch.token_file).exists() else "ok"
            note = "" if Path(ch.token_file).exists() else " (not logged in)"
            pills.append(f'<span class="pill {cls}">{esc(ch.label)}: {n}/{ch.daily_cap}{note}</span>')
        if view is not None:
            who = cfg.channel(view)
            streamers = ", ".join(who.streamers) if who.streamers else "everyone not on another channel"
            pills.append(f'<span class="pill">Streamers: {esc(streamers)}</span>')
    out.append(f'<div class="stats">{"".join(pills)}</div>')
    return "\n".join(out)


MAKE = "make"   # the `view` value of the Make clips page
NEAR = "near"
REPORT = "report"
STATS = "analytics"


def _near_misses(cfg: Config) -> list[Clip]:
    t = cfg.thresholds
    if t.near_miss_min >= t.min_virality:
        return []
    since = datetime.now(timezone.utc) - timedelta(days=NEAR_MISS_DAYS)
    return db.get_near_misses(cfg.db_path, t.near_miss_min, t.min_virality, since)


def render_near_page(cfg: Config, msg: str = "") -> str:
    """Clips that scored just under the bar: watch them and rescue the good ones."""
    all_pending = db.get_by_status(cfg.db_path, ClipStatus.PENDING_REVIEW)
    clips = _near_misses(cfg)
    t = cfg.thresholds
    parts = [_tabs(cfg, NEAR, all_pending)]
    if msg:
        parts.append(f'<div class="banner info">{esc(msg)}</div>')
    parts.append(f'<p class="muted">Claude scored these {t.near_miss_min:g}-{t.min_virality - 0.1:g}, just under '
                 f'your {t.min_virality:g}+ bar (no spoilers, last {NEAR_MISS_DAYS} days). <b>Rescue</b> moves a '
                 f'clip into the review queue. <b>Not good</b> hides it. Both teach ClipBot your taste.</p>')
    parts.append(f"<h2>Near misses ({len(clips)})</h2>")
    parts += [_near_card(c, cfg) for c in clips] or ['<p class="muted">None right now.</p>']
    return PAGE.replace("{{HEADING}}", "Near misses").replace("{{BODY}}", "\n".join(parts))


def _near_card(clip: Clip, cfg: Config) -> str:
    cid = esc(clip.id)
    title = (clip.title or "")[:TITLE_MAX]
    allowed = safety.has_permission(clip, cfg)
    return f"""
<article class="card" id="clip-{cid}">
  <video controls playsinline preload="none" src="/media/{cid}"></video>
  <div class="meta">
    <span class="streamer">{esc(clip.streamer)}{_channel_label(clip, cfg)}</span>
    <span class="score near">{clip.virality_score:.1f}</span>
  </div>
  <p class="reason">{esc(clip.reason)}</p>
  <form method="post">
    <input type="hidden" name="view" value="{NEAR}">
    <label>Title <span class="counter">{len(title)}/{TITLE_MAX}</span>
      <input name="title" maxlength="{TITLE_MAX}" value="{esc(title)}" class="title-input">
    </label>
    <input type="hidden" name="caption" value="{esc(clip.caption)}">
    <div class="row">
      <button class="btn approve" formaction="/clips/{cid}/rescue" {"" if allowed else "disabled"}>Rescue</button>
      <button class="btn reject" formaction="/clips/{cid}/reject">Not good</button>
    </div>
    <input name="note" placeholder="Why not? (optional, ClipBot learns from it)" class="note">
  </form>
</article>"""


def _since_label(hours: int) -> str:
    return f"last {hours} hours" if hours < 48 else f"last {hours // 24} days"


def render_report_page(cfg: Config, hours: int = 12) -> str:
    """What ClipBot did recently: clips made, how they scored, best per streamer, what broke."""
    all_pending = db.get_by_status(cfg.db_path, ClipStatus.PENDING_REVIEW)
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    clips = db.get_created_since(cfg.db_path, since)
    t = cfg.thresholds
    scored = [c for c in clips if c.virality_score is not None]
    spoilers = [c for c in clips if (c.reason or "").startswith("spoiler:")]
    passed = [c for c in scored if c not in spoilers and c.virality_score >= t.min_virality]
    near = [c for c in scored if c not in spoilers and t.near_miss_min <= c.virality_score < t.min_virality]
    failed = [c for c in clips if c.status == ClipStatus.FAILED]
    live = [c for c in clips if not (c.source_url or "").startswith("upload://")]

    parts = [_tabs(cfg, REPORT, all_pending)]
    choices = " · ".join(f'<a href="/report?hours={h}">{_since_label(h)}</a>' for h in (12, 24, 72, 168))
    parts.append(f'<p class="muted">{choices}</p>')
    parts.append(f"<h2>{esc(_since_label(hours).capitalize())}</h2>")
    tiles = [(len(clips), "clips made", f"{len(live)} live, {len(clips) - len(live)} from links"),
             (len(passed), f"scored {t.min_virality:g}+", "went to your review queue"),
             (len(near), "near misses", f"{t.near_miss_min:g}-{t.min_virality - 0.1:g}, on the Near misses tab"),
             (len(spoilers), "spoilers", "story scenes, never posted"),
             (len(failed), "failed", "see below")]
    parts.append('<div class="tiles">' + "".join(
        f'<div class="tile"><b>{n}</b><span>{esc(label)}</span><small>{esc(sub)}</small></div>'
        for n, label, sub in tiles) + "</div>")

    if scored:
        buckets = Counter(min(int(c.virality_score), 9) for c in scored if c not in spoilers)
        top = max(buckets.values()) if buckets else 1
        rows = "".join(
            f'<div class="bar"><span>{b}{"+" if b == 9 else ""}</span>'
            f'<i style="width:{100 * buckets.get(b, 0) / top:.0f}%" class="{"hit" if b >= t.min_virality else ""}"></i>'
            f'<em>{buckets.get(b, 0)}</em></div>'
            for b in range(1, 10))
        parts.append(f"<h2>Scores (not counting spoilers)</h2><div class=\"card\">{rows}</div>")

        best: dict[str, Clip] = {}
        for c in scored:
            if c not in spoilers and (c.streamer not in best or c.virality_score > best[c.streamer].virality_score):
                best[c.streamer] = c
        per = Counter(c.streamer for c in clips)
        parts.append("<h2>Best clip per streamer</h2>")
        for streamer, c in sorted(best.items(), key=lambda kv: -kv[1].virality_score):
            parts.append(f"""
<div class="mini">
  <div class="job"><b>{esc(c.title)}</b><br><span class="muted">{esc(streamer)} · {per[streamer]} clip{"s" if per[streamer] != 1 else ""}</span></div>
  <span class="score{" near" if c.virality_score < t.min_virality else ""}">{c.virality_score:.1f}</span>
</div>""")

    cams = facecam.warnings(cfg.clips_dir)
    if cams:
        parts.append("<h2>Facecam check</h2>")
        parts += [f'<div class="mini"><div class="job"><b>{esc(s)}</b><br><span class="muted">No face in the facecam '
                  f'area in the last {w.get("misses", 0)} clip{"s" if w.get("misses", 0) != 1 else ""}: they used '
                  f'the blurred layout. If the cam moved, re-measure it '
                  f'(<code>scripts/check_facecams.py</code>).</span></div></div>'
                  for s, w in sorted(cams.items())]
    if failed:
        reasons = Counter(_failure_kind(c.reason) for c in failed)
        parts.append("<h2>What went wrong</h2>")
        parts += [f'<div class="mini"><div class="job">{esc(r)}</div><span class="status failed">{n}x</span></div>'
                  for r, n in reasons.most_common()]
    if not clips:
        parts.append('<p class="muted">No clips in this time. Is ClipBot running and the Mac awake?</p>')
    return PAGE.replace("{{HEADING}}", "Report").replace("{{BODY}}", "\n".join(parts))


def _failure_kind(reason: str | None) -> str:
    """Group failure reasons into a few readable kinds."""
    r = reason or "unknown"
    rules = [("credit balance", "Claude was out of credits"), ("403", "Twitch refused to clip (blocked channel)"),
             ("reconnecting", "Stream recording was reconnecting"), ("invalid reply", "Claude's reply was invalid"),
             ("Claude API", "Claude API error"), ("DownloadError", "Download failed"),
             ("Timeout", "Network timeout"), ("ReadError", "Network dropped")]
    return next((label for key, label in rules if key in r), r[:80])


def _num(n: int | None) -> str:
    if n is None:
        return "hidden"
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.1f}K" if n >= 1e4 else f"{n:,}"


def render_analytics_page(cfg: Config, stats: list, msg: str = "") -> str:
    all_pending = db.get_by_status(cfg.db_path, ClipStatus.PENDING_REVIEW)
    parts = [_tabs(cfg, STATS, all_pending)]
    if msg:
        parts.append(f'<div class="banner info">{esc(msg)}</div>')
    parts.append('<p class="muted">Straight from YouTube, refreshed every 10 minutes. '
                 '<a href="/analytics?refresh=1">Refresh now</a></p>')
    for st in stats:
        ch = st.channel
        parts.append(f"<h2>{esc(ch.label)}</h2>")
        if not st.ok:
            state = analytics.login_state.get(ch.name, "")
            button = (f'<form method="post" action="/analytics/login/{esc(ch.name)}">'
                      f'<button class="btn small">Log in to show stats</button></form>') if st.needs_login else ""
            parts.append(f'<div class="card"><p class="muted">No stats: {esc(st.problem)}.'
                         f'{" Logging in again once fixes it (uploading keeps working)." if st.needs_login else ""}'
                         f'</p>{button}{f"<p class=muted>Login: {esc(state)}</p>" if state else ""}</div>')
            continue
        vids = st.videos
        week = [v for v in vids if v.published >= (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()]
        tiles = [(_num(st.subscribers), "subscribers", st.title),
                 (_num(st.total_views), "total views", f"{st.video_count} videos"),
                 (_num(sum(v.views for v in week)), "views, last 7 days", f"on {len(week)} new videos"),
                 (_num(sum(v.likes for v in vids)), "likes", f"newest {len(vids)} videos")]
        parts.append('<div class="tiles">' + "".join(
            f'<div class="tile"><b>{esc(n)}</b><span>{esc(label)}</span><small>{esc(sub)}</small></div>'
            for n, label, sub in tiles) + "</div>")
        for v in sorted(vids, key=lambda v: -v.views)[:25]:
            who = " · ".join(x for x in [v.streamer, f"score {v.score:g}" if v.score is not None else "",
                                         v.published[:10], v.privacy if v.privacy != "public" else ""] if x)
            parts.append(f"""
<div class="mini">
  <div class="job"><a href="{esc(v.url)}" target="_blank" rel="noopener"><b>{esc(v.title)}</b></a><br>
    <span class="muted">{esc(who)}</span></div>
  <span class="views">{esc(_num(v.views))} views<br><small>{v.likes} likes · {v.comments} comments</small></span>
</div>""")
        if not vids:
            parts.append('<p class="muted">No videos on this channel yet.</p>')
    scored = [v for st in stats if st.ok for v in st.videos if v.score is not None]
    if len(scored) >= 4:
        by_score: dict[float, list[int]] = {}
        for v in scored:
            by_score.setdefault(v.score, []).append(v.views)
        parts.append("<h2>Does Claude's score predict views?</h2>")
        parts += [f'<div class="mini"><div>Score {s:g}: {len(vs)} videos</div>'
                  f'<span class="views">avg {_num(round(sum(vs) / len(vs)))} views</span></div>'
                  for s, vs in sorted(by_score.items())]
    return PAGE.replace("{{HEADING}}", "Analytics").replace("{{BODY}}", "\n".join(parts))


def render_make_page(cfg: Config, msg: str = "") -> str:
    """Make clips from a video file or from Twitch/YouTube links, and watch them being made."""
    all_pending = db.get_by_status(cfg.db_path, ClipStatus.PENDING_REVIEW)
    names = [s.twitch_login for s in cfg.streamers if s.permission is True]
    options = "".join(f'<option value="{esc(n)}">{esc(n)}</option>' for n in names)
    parts = [_tabs(cfg, MAKE, all_pending)]
    if msg:
        parts.append(f'<div class="banner info">{esc(msg)}</div>')
    parts.append(f"""
<div class="card upload">
  <h2>From links</h2>
  <form method="post" action="/upload-links" id="link-form">
    <input type="hidden" name="view" value="{MAKE}">
    <label>Twitch VOD or YouTube links, one per line (up to {uploads.MAX_LINKS}). Add ?t=2h15m to start there.
      <textarea name="links" id="links" rows="5" placeholder="https://www.twitch.tv/videos/1234567890?t=2h15m" required></textarea></label>
    <label>Whose streams?
      <select name="streamer"><option value="">Work it out from each link</option>{options}</select></label>
    <button class="btn" id="make-clips">Make clips from links</button>
  </form>
</div>
<div class="card upload">
  <h2>From a video file</h2>
  <form method="post" action="/upload" enctype="multipart/form-data">
    <input type="hidden" name="view" value="{MAKE}">
    <label>A short clip, or a whole stream (ClipBot finds the best moments)
      <input type="file" name="video" accept="video/*" required></label>
    <label>Whose stream is it? (sets the facecam crop, the credit and the YouTube channel)
      <select name="streamer">{options}</select></label>
    <button class="btn">Upload</button>
  </form>
</div>""")

    jobs = list(reversed(list(uploads.jobs.values())))
    busy = [j for j in jobs if not j["done"]]
    parts.append(f"<h2>Working on ({len(busy)})</h2>")
    parts += [_job_row(j) for j in busy] or ['<p class="muted">Nothing right now.</p>']
    done = [j for j in jobs if j["done"]]
    if done:
        parts.append("<h2>Finished</h2>")
        parts += [_job_row(j) for j in done]

    made = db.get_uploaded(cfg.db_path)
    parts.append(f"<h2>Clips made from your videos and links ({len(made)})</h2>")
    parts += [_made_row(c) for c in made] or ['<p class="muted">None yet.</p>']
    if busy:   # refresh the progress by itself, but never while you're typing a link or picking a file
        parts.append(AUTO_REFRESH)
    return PAGE.replace("{{HEADING}}", "Make clips").replace("{{BODY}}", "\n".join(parts))


AUTO_REFRESH = """<script>
  setInterval(function () {
    var typing = document.getElementById('links').value.trim() ||
                 document.querySelector('input[type=file]').files.length ||
                 ['TEXTAREA', 'INPUT', 'SELECT'].indexOf((document.activeElement || {}).tagName) >= 0;
    if (!typing) { location.replace('/make'); }
  }, 15000);
</script>"""


def _job_row(job: dict) -> str:
    state = job["state"]
    cls = "failed" if state.startswith("failed") else "posted" if job["done"] and job["clips"] else ""
    return f"""
<div class="mini">
  <div class="job"><b>{esc(job["name"])}</b><br><span class="muted">{esc(job["streamer"])}</span></div>
  <span class="status {cls}">{esc(state)}</span>
</div>"""


def _made_row(clip: Clip) -> str:
    score = f" · score {clip.virality_score:g}/10" if clip.virality_score is not None else ""
    title = clip.title or "(not written yet)"
    review = ' <a href="/">review</a>' if clip.status == ClipStatus.PENDING_REVIEW else ""
    return f"""
<div class="mini">
  <div class="job"><b>{esc(title)}</b><br><span class="muted">{esc(clip.streamer)}{score}</span>{review}</div>
  <span class="status {esc(clip.status.value)}">{esc(clip.status.value.replace("_", " "))}</span>
</div>"""


def _hashtag_text(clip: Clip) -> str:
    return " ".join("#" + h.lstrip("#") for h in clip.hashtags if h.strip("# "))


def _channel_label(clip: Clip, cfg: Config) -> str:
    if not cfg.enable_youtube:
        return ""
    channel = cfg.channel_for(clip.streamer)
    target = esc(channel.label) if channel else "no channel!"
    return f' <span class="muted">→ {target}</span>'


def _card(clip: Clip, cfg: Config, view: str | None = None) -> str:
    cid = esc(clip.id)
    score = f"{clip.virality_score:.1f}" if clip.virality_score is not None else "?"
    allowed = safety.has_permission(clip, cfg)
    warning = "" if allowed else (
        f'<div class="banner bad">No permission from {esc(clip.streamer)}: this clip can\'t be posted.</div>')
    title = (clip.title or "")[:TITLE_MAX]
    return f"""
<article class="card" id="clip-{cid}">
  <video controls playsinline preload="metadata" src="/media/{cid}"></video>
  <div class="meta">
    <span class="streamer">{esc(clip.streamer)}{_channel_label(clip, cfg)}</span>
    <span class="score">{score}</span>
  </div>
  <p class="reason">{esc(clip.reason)}</p>
  {warning}
  <form method="post">
    <input type="hidden" name="view" value="{esc(view or "")}">
    <label>Title <span class="counter">{len(title)}/{TITLE_MAX}</span>
      <input name="title" maxlength="{TITLE_MAX}" value="{esc(title)}" class="title-input">
    </label>
    <label>Caption
      <textarea name="caption" rows="3" maxlength="{CAPTION_MAX}">{esc(clip.caption)}</textarea>
    </label>
    <p class="tags" data-tags="{esc(_hashtag_text(clip))}">{esc(_hashtag_text(clip))}</p>
    <div class="row">
      <button class="btn approve" formaction="/clips/{cid}/approve" {"" if allowed else "disabled"}>Approve</button>
      <button class="btn reject" formaction="/clips/{cid}/reject">Reject</button>
    </div>
    <input name="note" placeholder="Reject note (optional)" class="note">
    <div class="row">
      <button class="btn small" formaction="/clips/{cid}/save">Save edits</button>
      <button class="btn small copy" type="button">Copy caption</button>
      <a class="btn small" href="/download/{cid}">Download</a>
    </div>
  </form>
</article>"""


def _waiting_row(clip: Clip, cfg: Config, view: str | None = None) -> str:
    ok, reason = safety.can_post(clip, cfg)
    why = "ready, uploading or retry" if ok else reason
    return f"""
<div class="mini">
  <div><b>{esc(clip.title)}</b><br><span class="muted">{esc(clip.streamer)} · {esc(why)}</span></div>
  <form method="post" action="/clips/{esc(clip.id)}/approve">
    <input type="hidden" name="view" value="{esc(view or "")}"><button class="btn small">Retry</button></form>
</div>"""


def _recent_row(clip: Clip) -> str:
    link = ""
    for name, url in clip.platform_urls.items():
        if url.startswith("https://"):
            link += f' <a href="{esc(url)}" target="_blank" rel="noopener">{esc(name)}</a>'
    return f"""
<div class="mini">
  <div><b>{esc(clip.title)}</b><br><span class="muted">{esc(clip.streamer)}</span>{link}</div>
  <span class="status {esc(clip.status.value)}">{esc(clip.status.value)}</span>
</div>"""


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ClipBot review</title>
<style>
  :root { --bg:#0e0f13; --card:#181a21; --text:#eceef3; --muted:#8a90a0; --line:#2a2d38;
          --green:#1fbf5f; --red:#e5484d; --blue:#3b82f6; --amber:#f5a524; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font:16px/1.4 -apple-system, system-ui, sans-serif; }
  main { max-width:560px; margin:0 auto; padding:16px; }
  h1 { font-size:22px; margin:4px 0 12px; }
  h2 { font-size:17px; margin:28px 0 10px; color:var(--muted); }
  .banner { padding:12px 14px; border-radius:12px; margin:10px 0; font-weight:600; }
  .banner.bad { background:#3a1416; color:#ffb4b6; }
  .banner.info { background:#14233a; color:#b8d4ff; }
  .stats { display:flex; gap:8px; flex-wrap:wrap; margin:10px 0; }
  .pill { background:var(--card); border:1px solid var(--line); border-radius:999px; padding:6px 12px; font-size:14px; }
  .pill.bad { border-color:var(--red); color:#ffb4b6; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:16px; padding:12px; margin:14px 0; }
  video { width:100%; max-height:70vh; background:#000; border-radius:12px; display:block; }
  .meta { display:flex; justify-content:space-between; align-items:center; margin:10px 0 4px; }
  .streamer { font-weight:700; }
  .score { background:var(--amber); color:#111; font-weight:800; border-radius:10px; padding:4px 10px; }
  .reason, .muted { color:var(--muted); font-size:14px; }
  label { display:block; margin:10px 0; font-size:14px; color:var(--muted); }
  .counter { float:right; }
  .counter.full { color:var(--amber); }
  input, textarea { width:100%; margin-top:4px; padding:12px; font-size:16px; color:var(--text);
                    background:#0f1117; border:1px solid var(--line); border-radius:10px; }
  .tags { color:var(--blue); font-size:14px; }
  .row { display:flex; gap:10px; margin:10px 0; }
  .btn { flex:1; display:inline-flex; align-items:center; justify-content:center; min-height:56px;
         border:0; border-radius:12px; font-size:18px; font-weight:700; color:#fff; background:#2a2d38;
         text-decoration:none; cursor:pointer; }
  .btn.small { min-height:44px; font-size:15px; font-weight:600; }
  .btn.approve { background:var(--green); }
  .btn.reject { background:var(--red); }
  .btn:disabled { opacity:.35; }
  .note { margin:0; }
  .mini { display:flex; justify-content:space-between; align-items:center; gap:10px; padding:10px 12px;
          background:var(--card); border:1px solid var(--line); border-radius:12px; margin:8px 0; }
  .mini .btn { flex:0 0 auto; padding:0 16px; }
  .mini a { color:var(--blue); }
  .status { font-size:13px; padding:4px 8px; border-radius:8px; background:#2a2d38; white-space:nowrap; }
  .status.posted { background:#123d24; color:#8ff0b4; }
  .status.failed, .status.rejected { background:#3a1416; color:#ffb4b6; }
  .upload h2 { margin-top:0; }
  .job { min-width:0; overflow-wrap:anywhere; }
  a.banner { display:block; text-decoration:none; color:inherit; }
  .upload .btn { width:100%; margin:6px 0; }
  .upload textarea { box-sizing:border-box; }
  select { width:100%; margin-top:4px; padding:12px; font-size:16px; color:var(--text);
           background:#0f1117; border:1px solid var(--line); border-radius:10px; }
  .tabs { display:flex; gap:8px; overflow-x:auto; margin:4px 0 12px; }
  .tab { flex:0 0 auto; padding:10px 14px; border-radius:12px; background:var(--card);
         border:1px solid var(--line); color:var(--text); text-decoration:none; font-weight:600; }
  .tab.on { background:var(--blue); border-color:var(--blue); }
  .score.near { background:#3a3f4f; color:var(--text); }
  a { color:var(--blue); }
  .tiles { display:grid; grid-template-columns:repeat(auto-fill, minmax(150px, 1fr)); gap:10px; }
  .tile { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:12px;
          display:flex; flex-direction:column; gap:2px; }
  .tile b { font-size:26px; }
  .tile small, .views small { color:var(--muted); font-size:12px; }
  .bar { display:grid; grid-template-columns:28px 1fr 36px; align-items:center; gap:8px; margin:4px 0; }
  .bar i { display:block; height:14px; min-width:2px; border-radius:6px; background:#3a3f4f; }
  .bar i.hit { background:var(--green); }
  .bar em { font-style:normal; color:var(--muted); font-size:13px; text-align:right; }
  .views { text-align:right; white-space:nowrap; font-weight:700; }
</style>
</head>
<body>
<main>
<h1>{{HEADING}}</h1>
{{BODY}}
</main>
<script>
  // Live title character counter.
  document.querySelectorAll('.title-input').forEach(function (input) {
    var counter = input.closest('label').querySelector('.counter');
    function update() {
      counter.textContent = input.value.length + '/' + input.maxLength;
      counter.classList.toggle('full', input.value.length >= input.maxLength);
    }
    input.addEventListener('input', update);
  });

  // Copy title + caption + hashtags. navigator.clipboard only works on https/localhost,
  // so fall back to the old execCommand trick when opened over plain http on a phone.
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    var area = document.createElement('textarea');
    area.value = text;
    document.body.appendChild(area);
    area.select();
    document.execCommand('copy');
    area.remove();
    return Promise.resolve();
  }
  document.querySelectorAll('.copy').forEach(function (button) {
    button.addEventListener('click', function () {
      var form = button.closest('form');
      var field = function (name) { return form.querySelector('[name="' + name + '"]').value; };
      var text = [field('title'), field('caption'), form.querySelector('.tags').dataset.tags]
        .filter(Boolean).join('\\n\\n');
      copyText(text).then(function () {
        button.textContent = 'Copied!';
        setTimeout(function () { button.textContent = 'Copy caption'; }, 1500);
      });
    });
  });
</script>
</body>
</html>
"""
