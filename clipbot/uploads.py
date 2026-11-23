"""Make clips from a video you drop on the dashboard (a VOD, a recording, a clip you saved).

    short video (<= 60s)  -> it IS the clip
    longer video          -> look at it in 5-minute chunks: transcript (whisper) + a small frame
                             every 6s go to Claude, which names the best moments (start, end, score).
                             The best ones (up to 10, no overlaps) are cut out as raw clips.

Every clip then goes through the normal pipeline as DOWNLOADED: editor -> writer (which picks
the tight cut and the title) -> review queue. Nothing here posts anything.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from clipbot import db
from clipbot.config import Config
from clipbot.editor import captions, ffmpeg
from clipbot.models import Clip, ClipStatus
from clipbot.writer.parse import extract_json

log = logging.getLogger(__name__)

VIDEO_TYPES = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".ts", ".flv"}
SHORT_VIDEO = 60.0          # this long or shorter: the whole video is one clip
CHUNK_SECONDS = 300         # Claude looks at 5 minutes at a time
FRAME_EVERY = 6             # 50 small frames per chunk: sparser frames miss a 3-second crash
FRAME_WIDTH = 320           # 320x180 is ~80 tokens a frame: a 3-hour VOD costs well under $1
MAX_CLIPS = 10              # per uploaded video
MIN_SCORE = 5.0             # lower is skipped; the writer judges each clip again in detail
PAD_BEFORE, PAD_AFTER = 4.0, 3.0   # extra room around the moment; the writer cuts it tight later
MIN_CLIP, MAX_CLIP = 8.0, 45.0
MAX_TOKENS = 2000
MAX_LINKS = 20              # links pasted at once
MAX_JOBS_SHOWN = 30

# Upload jobs, newest last, shown on the dashboard. In memory only: fine for a progress display.
jobs: dict[str, dict] = {}
_tasks: set[asyncio.Task] = set()

FINDER_PROMPT = """\
You find the best moments in a long gaming stream video, to turn into short vertical clips
(YouTube Shorts / TikTok, 15-40 seconds).

You get one chunk of the video: frames (one every ~6 seconds, labelled with their time) and the
transcript of what the streamer says, with times. All times are seconds from the start of the
WHOLE video. The frames usually show gameplay with the streamer's webcam somewhere on screen.

A great moment: something funny, shocking, absurd or impressive happens (a crash, a fail, a
WASTED screen, chaos, a great line), the streamer reacts loudly, and a stranger gets it instantly.
Skip: story cutscenes (spoilers, Rockstar takes them down), menus, loading screens, ads, slow
driving, quiet talking. If nothing in the chunk is good, return an empty list. A low score is fine.

Reply with JSON only, no markdown:
{"moments": [{"start": number, "end": number, "score": number 1-10, "why": "one line"}]}
At most 3 moments. start/end bracket the whole moment including the reaction (10-40 seconds).
"""


def new_job(name: str, streamer: str) -> str:
    job_id = uuid.uuid4().hex[:8]
    jobs[job_id] = {"name": name, "streamer": streamer, "state": "uploaded", "clips": 0,
                    "started": time.time(), "done": False}
    while len(jobs) > MAX_JOBS_SHOWN:            # forget the oldest *finished* ones
        old = next((k for k, j in jobs.items() if j["done"]), None)
        if old is None:
            break
        jobs.pop(old)
    return job_id


def _set(job_id: str, state: str, **extra) -> None:
    if job_id in jobs:
        jobs[job_id].update(state=state, **extra)
        _save()
    log.info("upload %s: %s", job_id, state)


# ---------- the queue survives a restart ----------
# Every job remembers how to start it again ("redo"). The list is written to
# clips/uploads/queue.json on each change; at startup, resume() puts unfinished jobs back in line.

_queue_file: Path | None = None   # set by resume(); tests leave it None and nothing is written


def _save() -> None:
    if _queue_file is None:
        return
    import json
    try:
        tmp = _queue_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(jobs, indent=1))
        tmp.replace(_queue_file)
    except Exception:
        log.exception("could not save the upload queue to %s", _queue_file)


def resume(cfg: Config) -> int:
    """Load the saved queue and restart unfinished jobs, oldest first. Returns how many restarted.
    Needs a running event loop. A job cut off halfway starts that video again from the beginning
    (its clips can't double up: they're named after the job and the moment's time)."""
    import json
    global _queue_file
    _queue_file = Path(cfg.clips_dir) / "uploads" / "queue.json"
    _queue_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        saved = json.loads(_queue_file.read_text()) if _queue_file.exists() else {}
    except Exception:
        log.exception("upload queue file %s is unreadable, starting with an empty queue", _queue_file)
        saved = {}
    restarted = 0
    for job_id, job in saved.items():
        jobs[job_id] = job
        if job.get("done"):
            continue
        redo = job.get("redo") or {}
        if redo.get("file") and redo.get("streamer") and Path(redo["file"]).exists():
            start(cfg, Path(redo["file"]), redo["streamer"], job_id, link=redo.get("link"))
        elif redo.get("link"):
            start_link(cfg, redo["link"], redo.get("streamer"), job_id)
        else:
            job.update(state="failed: ClipBot restarted and the video is gone, add it again", done=True)
            continue
        job["state"] = "waiting in line (after a restart)"
        restarted += 1
    _save()
    if restarted:
        log.info("upload queue: restarted %d unfinished jobs after a restart", restarted)
    return restarted


def start(cfg: Config, video: Path, streamer: str, job_id: str, link: str | None = None) -> None:
    """Process an upload in the background (needs a running event loop).
    `link` = where it was downloaded from, so a restart can fetch it again if the file is gone."""
    _remember(job_id, file=str(video), streamer=streamer, **({"link": link} if link else {}))
    _spawn(_file_job(cfg, video, streamer, job_id), job_id)


def start_link(cfg: Config, url: str, streamer: str | None, job_id: str) -> None:
    """Download a VOD link, then process it like an upload (in the background)."""
    _remember(job_id, link=url, streamer=streamer)
    _spawn(_link_job(cfg, url, streamer, job_id), job_id)


def _keep_for_resume(job_id: str, video: Path, streamer: str) -> None:
    """Paused for credits: keep the downloaded video so the restart doesn't download it again."""
    redo = dict(jobs.get(job_id, {}).get("redo") or {})
    _remember(job_id, **{**redo, "file": str(video), "streamer": streamer})
    _set(job_id, PAUSED_STATE)


def _remember(job_id: str, **redo) -> None:
    if job_id in jobs:
        jobs[job_id]["redo"] = redo
        _save()


def _spawn(coro, job_id: str) -> None:
    task = asyncio.create_task(coro, name=f"upload-{job_id}")
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# Downloading uses the internet, watching uses the Mac and Claude: do both at once, in order.
# The next link downloads while the current one is watched. At most 2 videos (~3 GB each) are
# on disk at a time, so a fast download can't run ahead and fill the disk.
_on_disk = asyncio.Semaphore(2)
_downloading = asyncio.Semaphore(1)
_watching = asyncio.Semaphore(1)     # whisper + Claude: one video at a time keeps the Mac usable


async def _watch(cfg: Config, video: Path, streamer: str, job_id: str) -> list[str]:
    if _watching.locked():
        _set(job_id, "downloaded, waiting its turn to be watched")
    async with _watching:
        if paused:
            _keep_for_resume(job_id, video, streamer)
            return []
        return await process_upload(cfg, video, streamer, job_id)


PAUSED_STATE = "paused: Claude is out of credits. Add credits, then restart ClipBot"


async def _link_job(cfg: Config, url: str, streamer: str | None, job_id: str) -> list[str]:
    if _on_disk.locked() or _downloading.locked():
        _set(job_id, "waiting in line")
    async with _on_disk:
        if paused:                              # don't download 4 GB that can't be watched
            _set(job_id, PAUSED_STATE)
            return []
        async with _downloading:
            got = await _download_step(cfg, url, streamer, job_id)
        if got is None:
            return []
        return await _watch(cfg, *got, job_id)


async def _file_job(cfg: Config, video: Path, streamer: str, job_id: str) -> list[str]:
    return await _watch(cfg, video, streamer, job_id)


# ---------- links (Twitch VODs, YouTube videos) ----------

LINK_HOSTS = ("twitch.tv", "youtube.com", "youtu.be")
LINK_FORMAT = "720p/best[height<=720]/best"   # 720p30: ~1 GB/hour and 4x faster than 1080p60 to fetch


def check_link(url: str) -> str:
    """Return the cleaned link, or raise ValueError saying what's wrong with it."""
    from urllib.parse import urlparse
    url = url.strip()
    host = (urlparse(url).hostname or "").lower()
    if urlparse(url).scheme not in ("http", "https") or not any(
            host == h or host.endswith("." + h) for h in LINK_HOSTS):
        raise ValueError(f"Only Twitch or YouTube links work (got '{url[:80]}')")
    return url


MAX_LINK_SECONDS = 3 * 3600   # a 40-hour marathon VOD is 130 GB: take 3 hours (from ?t= if given)


def link_start(url: str) -> float:
    """The ?t=1h2m3s in a Twitch/YouTube link, in seconds (0 if none)."""
    import re
    from urllib.parse import parse_qs, urlparse
    t = (parse_qs(urlparse(url).query).get("t") or [""])[0]
    if t.isdigit():
        return float(t)
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", t)
    return float(int(m[1] or 0) * 3600 + int(m[2] or 0) * 60 + int(m[3] or 0)) if t and m else 0.0


async def link_info(url: str) -> tuple[str, float]:
    """(channel login, length in seconds) of a link, asked from yt-dlp without downloading."""
    from clipbot.detector.downloader import _yt_dlp_path
    proc = await asyncio.create_subprocess_exec(
        _yt_dlp_path(), "--skip-download", "--no-playlist", "--print", "%(uploader_id)s %(duration)s", url,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), 60)
    if proc.returncode != 0:
        raise RuntimeError(f"can't open the link: {err.decode(errors='replace').strip()[-200:]}")
    owner, _, duration = out.decode().strip().rpartition(" ")
    try:
        return owner.lower(), float(duration)
    except ValueError:
        return owner.lower() or duration.lower(), 0.0


async def download_link(url: str, dest: Path, job_id: str, section: tuple[float, float] | None = None) -> Path:
    """Download a VOD (or just `section`, in seconds) with yt-dlp, showing progress on the dashboard."""
    from clipbot.detector.downloader import _yt_dlp_path
    import re
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)        # a half download from before a restart: yt-dlp would keep it
    cut = ["--download-sections", f"*{section[0]:.0f}-{section[1]:.0f}"] if section else []
    proc = await asyncio.create_subprocess_exec(
        _yt_dlp_path(), "--no-playlist", "--newline", "--no-part", "-f", LINK_FORMAT, *cut,
        "--merge-output-format", "mp4", "-o", str(dest), url,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    shown, tail = -10, []
    async for raw in proc.stdout:
        line = raw.decode(errors="replace").strip()
        tail = (tail + [line])[-5:]
        m = re.search(r"\[download\]\s+([\d.]+)%", line)
        if m and float(m.group(1)) >= shown + 5:
            shown = int(float(m.group(1)))
            _set(job_id, f"downloading {shown}%")
    await proc.wait()
    if proc.returncode < 0 or any("received signal" in line for line in tail):
        # killed from outside (ClipBot is stopping): not the link's fault. Leave the job
        # unfinished so it's picked up again at the next start, instead of marking it failed.
        log.warning("upload %s: download was stopped from outside, it will resume at the next start", job_id)
        raise asyncio.CancelledError
    if proc.returncode != 0 or not dest.exists() or dest.stat().st_size == 0:
        raise RuntimeError(f"download failed: {' | '.join(tail)[-300:]}")
    log.info("upload %s: downloaded %s (%.0f MB)", job_id, url, dest.stat().st_size / 1e6)
    return dest


# ---------- fast download: Twitch VODs are a playlist of 10-second pieces ----------
# yt-dlp hands a section to ffmpeg, which fetches one piece at a time: on a slow Twitch server
# that ran at 35 KB/s (3 hours of video took most of a day). Fetching 8 pieces at once ran
# ~13x faster than real time. Anything that isn't a plain playlist (YouTube) uses yt-dlp.

PIECES_AT_ONCE = 8
PIECE_TRIES = 8          # with waits of 2, 4 ... 30s: rides out a short Wi-Fi drop
PIECE_TIMEOUT = 60


# httpx logs every request: a 3-hour download is ~1,100 pieces, which would bury the real log lines
logging.getLogger("httpx").addFilter(lambda record: ".ts " not in record.getMessage())


class OutOfCredits(Exception):
    """Claude refuses every call (no credits / bad key): no point watching anything."""


paused: str | None = None   # set when Claude is out of credits; a restart clears it


def _claude_unusable(e: Exception) -> bool:
    import anthropic
    text = str(e).lower()
    return isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)) or (
        isinstance(e, anthropic.BadRequestError) and ("credit balance" in text or "billing" in text))


class NotAPlaylist(Exception):
    pass


async def fetch_link(url: str, dest: Path, job_id: str, section: tuple[float, float]) -> Path:
    try:
        return await download_pieces(url, dest, job_id, section)
    except NotAPlaylist as e:
        log.info("upload %s: %s, downloading with yt-dlp instead", job_id, e)
        return await download_link(url, dest, job_id, section)


async def _playlist_url(url: str) -> str:
    from clipbot.detector.downloader import _yt_dlp_path
    proc = await asyncio.create_subprocess_exec(
        _yt_dlp_path(), "--no-playlist", "-g", "-f", LINK_FORMAT, url,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), 60)
    lines = out.decode().split()
    if proc.returncode != 0 or len(lines) != 1 or ".m3u8" not in lines[0]:
        raise NotAPlaylist("not a single video playlist")
    return lines[0]


def parse_playlist(text: str, base: str) -> list[tuple[float, float, str, str | None]]:
    """Media playlist -> [(start, length, url, header url or None)] for every piece, in order.
    Newer Twitch VODs use MP4 pieces that only play after their header (#EXT-X-MAP)."""
    import re
    from urllib.parse import urljoin
    if "#EXTINF" not in text:
        raise NotAPlaylist("playlist has no pieces")
    if "#EXT-X-KEY" in text and "METHOD=NONE" not in text:
        raise NotAPlaylist("playlist is encrypted")
    pieces, t, length, header = [], 0.0, None, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', line)
            if not m or "BYTERANGE" in line:
                raise NotAPlaylist("playlist header is in a form we don't handle")
            header = urljoin(base, m.group(1))
        elif line.startswith("#EXTINF:"):
            length = float(line[8:].split(",")[0])
        elif line and not line.startswith("#") and length is not None:
            pieces.append((t, length, urljoin(base, line), header))
            t += length
            length = None
    return pieces


def pick_pieces(pieces: list[tuple], start: float, end: float) -> list[tuple]:
    return [p for p in pieces if p[0] + p[1] > start and p[0] < end]


async def download_pieces(url: str, dest: Path, job_id: str, section: tuple[float, float]) -> Path:
    import httpx
    playlist = await _playlist_url(url)
    async with httpx.AsyncClient(timeout=PIECE_TIMEOUT, follow_redirects=True) as http:
        resp = await http.get(playlist)
        resp.raise_for_status()
        wanted = pick_pieces(parse_playlist(resp.text, playlist), *section)
        if not wanted:
            raise RuntimeError(f"no video between {section[0]:.0f}s and {section[1]:.0f}s")
        log.info("upload %s: fetching %d pieces (%.0f-%.0fs), %d at once", job_id, len(wanted),
                 wanted[0][0], wanted[-1][0] + wanted[-1][1], PIECES_AT_ONCE)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f"clipbot_{job_id}_", dir=dest.parent) as work:
            work_dir = Path(work)
            gate, got, shown = asyncio.Semaphore(PIECES_AT_ONCE), 0, -10

            async def get(piece_url: str, what: str) -> bytes:
                for attempt in range(1, PIECE_TRIES + 1):
                    try:
                        r = await http.get(piece_url)
                        r.raise_for_status()
                        return r.content
                    except Exception as e:
                        if attempt == PIECE_TRIES:
                            raise RuntimeError(f"{what} failed {PIECE_TRIES} times: {type(e).__name__} {e}".strip())
                        await asyncio.sleep(min(30, 2 * attempt))

            headers = {}                           # header url -> bytes (MP4-piece VODs)
            for h in dict.fromkeys(p[3] for p in wanted if p[3]):
                headers[h] = await get(h, "video header")

            async def fetch(i: int, piece_url: str) -> None:
                nonlocal got, shown
                async with gate:
                    (work_dir / f"{i:06d}.part").write_bytes(await get(piece_url, f"piece {i}"))
                got += 1
                pct = got * 100 // len(wanted)
                if pct >= shown + 5:
                    shown = pct
                    _set(job_id, f"downloading {pct}%")

            tasks = [asyncio.create_task(fetch(i, p[2])) for i, p in enumerate(wanted)]
            try:
                await asyncio.gather(*tasks)
            finally:
                for t in tasks:
                    t.cancel()
            # pieces join end to end (.ts as they are; MP4 pieces after their header)
            joined = work_dir / ("all.mp4" if headers else "all.ts")
            with joined.open("wb") as out:
                header = None
                for i, p in enumerate(wanted):
                    if p[3] and p[3] != header:
                        header = p[3]
                        out.write(headers[header])
                    piece = work_dir / f"{i:06d}.part"
                    out.write(piece.read_bytes())
                    piece.unlink()
            _set(job_id, "downloading 100% (packing)")
            await ffmpeg.run([ffmpeg.ffmpeg_bin(), "-v", "error", "-y", "-i", str(joined), "-c", "copy",
                              "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(dest)])
    log.info("upload %s: downloaded %s (%.0f MB)", job_id, url, dest.stat().st_size / 1e6)
    return dest


async def _download_step(cfg: Config, url: str, streamer: str | None, job_id: str) -> tuple[Path, str] | None:
    """Link -> (whose stream?) -> downloaded file. Returns (file, streamer), or None if it failed
    (the job then says why). Raises only CancelledError (ClipBot stopping: resumed next start)."""
    dest = Path(cfg.clips_dir) / "uploads" / f"{job_id}.mp4"
    try:
        _set(job_id, "checking the link")
        owner, length = await link_info(url)
        if not streamer:
            s = cfg.streamer(owner)
            if s is None or s.permission is not True:
                raise RuntimeError(f"'{owner}' isn't one of your streamers with permission")
            streamer = s.twitch_login
            if job_id in jobs:
                jobs[job_id]["streamer"] = streamer
        start = link_start(url)
        section = None
        if start or length > MAX_LINK_SECONDS:
            section = (start, min(length or start + MAX_LINK_SECONDS, start + MAX_LINK_SECONDS))
            log.info("upload %s: %.1fh video, taking %.0f-%.0fs", job_id, length / 3600, *section)
        _set(job_id, "downloading")
        await fetch_link(url, dest, job_id, section or (0.0, length or float(MAX_LINK_SECONDS)))
        return dest, streamer
    except Exception as e:
        log.exception("upload %s (%s) failed", job_id, url)
        _set(job_id, f"failed: {e}", done=True)
        for leftover in dest.parent.glob(f"{job_id}*"):    # half-downloaded files
            leftover.unlink(missing_ok=True)
        return None


async def process_link(cfg: Config, url: str, streamer: str | None, job_id: str) -> list[str]:
    """Link -> download -> process_upload, straight through (the queue uses the two steps)."""
    got = await _download_step(cfg, url, streamer, job_id)
    return await process_upload(cfg, *got, job_id) if got else []


async def process_upload(cfg: Config, video: Path, streamer: str, job_id: str) -> list[str]:
    """Turn an uploaded video into DOWNLOADED clips. Returns the new clip ids. Never raises."""
    name = jobs.get(job_id, {}).get("name", video.name)
    keep_video = False
    try:
        info = await ffmpeg.probe(video)
        if info.duration <= SHORT_VIDEO:
            moments = [(0.0, info.duration, None, "uploaded clip")]
        else:
            moments = await find_moments(cfg, video, info.duration, job_id)
        moments = pick(moments, info.duration)
        _set(job_id, f"cutting {len(moments)} clips" if moments else "no good moments found")
        ids = []
        for start, end, score, why in moments:
            cid = await _save_clip(cfg, video, streamer, job_id, name, start, end, score, why)
            if cid:
                ids.append(cid)
        _set(job_id, f"done: {len(ids)} clips sent to editing" if ids else "done: no good moments found",
             clips=len(ids), done=True)
        return ids
    except OutOfCredits as e:
        global paused
        paused = str(e)
        log.error("upload %s: Claude is out of credits, pausing all video jobs until a restart: %s", job_id, e)
        keep_video = True                       # not done: resume() watches it again after the restart
        _keep_for_resume(job_id, video, streamer)
        return []
    except Exception as e:
        log.exception("upload %s (%s) failed", job_id, name)
        _set(job_id, f"failed: {e}", done=True)
        return []
    finally:
        if not keep_video:
            video.unlink(missing_ok=True)       # the clips are cut out; the big upload isn't needed


# ---------- finding moments ----------

async def find_moments(cfg: Config, video: Path, duration: float, job_id: str) -> list[tuple]:
    if not cfg.secrets.anthropic_api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not set, can't look for moments in a long video")
    found = []
    starts = list(range(0, int(duration), CHUNK_SECONDS))
    length = {s: min(CHUNK_SECONDS, duration - s) for s in starts}

    def prepare(i: int) -> asyncio.Task | None:
        return asyncio.create_task(_chunk_content(video, starts[i], length[starts[i]])) if i < len(starts) else None

    upcoming = prepare(0)
    try:
        for n, chunk_start in enumerate(starts, 1):
            _set(job_id, f"watching part {n}/{len(starts)}")
            current, upcoming = upcoming, None
            try:
                content = await current
                upcoming = prepare(n)           # the Mac readies the next part while Claude looks at this one
                reply = await ask_claude(cfg, content)
                got = parse_moments(reply, chunk_start, chunk_start + length[chunk_start])
                log.info("upload %s: part %d/%d -> %d moments %s", job_id, n, len(starts), len(got),
                         [(round(s), round(e), sc) for s, e, sc, _ in got])
                found += got
            except Exception as e:              # one bad chunk shouldn't lose the whole video
                if _claude_unusable(e):
                    raise OutOfCredits(str(e)) from e
                log.warning("upload %s: part %d/%d skipped: %s", job_id, n, len(starts), e)
                if upcoming is None:
                    upcoming = prepare(n)
    finally:
        if upcoming is not None:
            upcoming.cancel()
    return found


async def _chunk_content(video: Path, start: float, length: float) -> list[dict]:
    with tempfile.TemporaryDirectory(prefix="clipbot_upload_") as work:
        work_dir = Path(work)
        lines = []
        wav = work_dir / "a.wav"
        try:
            await ffmpeg.run(ffmpeg.build_extract_audio_command(video, wav, start, length))
            lines = [f"[{start + t:.0f}s] {text}" for t, text in await asyncio.to_thread(captions.transcribe_lines, wav)]
        except Exception as e:
            log.warning("upload: no transcript for %.0f-%.0fs: %s", start, start + length, e)
        frames = await _frames(video, start, length, work_dir)
        blocks: list[dict] = [{"type": "text", "text": f"Video chunk {start:.0f}s to {start + length:.0f}s."}]
        for i, f in enumerate(frames):
            blocks.append({"type": "text", "text": f"t={start + i * FRAME_EVERY:.0f}s"})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                       "data": base64.b64encode(f.read_bytes()).decode()}})
    transcript = "\n".join(lines) or "(no speech)"
    blocks.append({"type": "text", "text": f"Transcript:\n{transcript}\n\nFind the best moments. JSON only."})
    return blocks


async def _frames(video: Path, start: float, length: float, work_dir: Path) -> list[Path]:
    """A small frame every FRAME_EVERY seconds. Tries keyframes only first: Twitch has one every
    2s, so that's 5x faster with the same frames. A video with sparse keyframes (some uploads)
    would lose frames that way, so then it decodes everything instead."""
    def grab(fast: bool) -> list[str]:
        return [ffmpeg.ffmpeg_bin(), "-v", "error", "-y", *(["-skip_frame", "nokey"] if fast else []),
                "-ss", f"{start:.2f}", "-t", f"{length:.2f}", "-i", str(video),
                "-vf", f"fps=1/{FRAME_EVERY},scale={FRAME_WIDTH}:-2", "-q:v", "6", str(work_dir / "f%03d.jpg")]
    expected = int(length // FRAME_EVERY)
    await ffmpeg.run(grab(fast=True))
    frames = sorted(work_dir.glob("f*.jpg"))
    if len(frames) < expected:
        for f in frames:
            f.unlink()
        await ffmpeg.run(grab(fast=False))
        frames = sorted(work_dir.glob("f*.jpg"))
    return frames


def transcript_lines(words: list[captions.Word], offset: float, max_words: int = 14, gap: float = 1.5) -> list[str]:
    """Words -> '[123s] text' lines, a new line after a pause or every max_words words."""
    lines, cur, cur_start, last_end = [], [], 0.0, None
    for w in words:
        if cur and (len(cur) >= max_words or w.start - last_end > gap):
            lines.append(f"[{offset + cur_start:.0f}s] {' '.join(cur)}")
            cur = []
        if not cur:
            cur_start = w.start
        cur.append(w.text)
        last_end = w.end
    if cur:
        lines.append(f"[{offset + cur_start:.0f}s] {' '.join(cur)}")
    return lines


async def ask_claude(cfg: Config, content: list[dict]) -> str:
    from clipbot.writer import _get_client   # shares the writer's one reusable API client
    response = await _get_client(cfg.secrets.anthropic_api_key).messages.create(
        model=cfg.writer_model, max_tokens=MAX_TOKENS, system=FINDER_PROMPT,
        messages=[{"role": "user", "content": content}], output_config={"effort": "low"},
    )
    return "".join(b.text for b in response.content if getattr(b, "type", None) == "text")


def parse_moments(reply: str, lo: float, hi: float) -> list[tuple]:
    """Claude's reply -> [(start, end, score, why)], skipping anything malformed (logged)."""
    out = []
    for m in extract_json(reply).get("moments") or []:
        try:
            start, end, score = float(m["start"]), float(m["end"]), float(m["score"])
        except (KeyError, TypeError, ValueError):
            log.warning("upload: skipping malformed moment %r", m)
            continue
        if not (lo - 5 <= start < end <= hi + 30):
            log.warning("upload: skipping moment outside the chunk %r", m)
            continue
        out.append((start, end, score, str(m.get("why", ""))[:300]))
    return out


def pick(moments: list[tuple], duration: float) -> list[tuple]:
    """Best first, padded, clamped to MIN_CLIP..MAX_CLIP, no overlaps, at most MAX_CLIPS."""
    chosen = []
    for start, end, score, why in sorted(moments, key=lambda m: -(m[2] or 10)):
        if score is not None and score < MIN_SCORE:
            continue
        if score is not None:                       # a found moment (not a whole short upload)
            start, end = max(0.0, start - PAD_BEFORE), min(duration, end + PAD_AFTER)
        end = min(end, start + MAX_CLIP)
        if end - start < MIN_CLIP:
            continue
        if any(start < e and s < end for s, e, *_ in chosen):
            continue
        chosen.append((start, end, score, why))
        if len(chosen) >= MAX_CLIPS:
            break
    return sorted(chosen)


# ---------- saving ----------

async def _save_clip(cfg: Config, video: Path, streamer: str, job_id: str, name: str,
                     start: float, end: float, score: float | None, why: str) -> str | None:
    clip = Clip(streamer=streamer, twitch_clip_id=f"upload-{job_id}-{int(start)}",
                source_url=f"upload://{name}#t={int(start)}", spike_score=score or 0.0, reason=why)
    if not db.insert_clip(cfg.db_path, clip):
        return None
    dest = (cfg.raw_dir / f"{clip.id}.mp4").resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        if score is None and video.suffix.lower() == ".mp4":
            await asyncio.to_thread(shutil.copyfile, video, dest)     # short upload: use as is
        else:
            await ffmpeg.run([ffmpeg.ffmpeg_bin(), "-v", "error", "-y", "-ss", f"{start:.2f}", "-i", str(video),
                              "-t", f"{end - start:.2f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", str(dest)])
    except Exception as e:
        log.error("upload %s: could not cut %.0f-%.0fs: %s", job_id, start, end, e)
        db.update_status(cfg.db_path, clip.id, ClipStatus.FAILED, reason=f"upload cut failed: {e}")
        return None
    db.update_status(cfg.db_path, clip.id, ClipStatus.DOWNLOADED, raw_path=str(dest))
    return clip.id


def is_upload(clip: Clip) -> bool:
    return (clip.source_url or "").startswith("upload://")
