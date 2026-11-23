"""Detector stage: watch Twitch chat, spot hype spikes, clip + download them.

Public entry point: `run_detector(cfg, replay_log=..., replay_video=..., stop=...)`.
Output: a row in `clips` with status `downloaded` and the mp4 in `cfg.raw_dir/<id>.mp4`.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from clipbot import db
from clipbot.config import Config
from clipbot.models import Clip, ClipStatus
from clipbot.detector.downloader import download_clip
from clipbot.detector.irc import chat_messages
from clipbot.detector.recorder import StreamRecorder
from clipbot.detector.spike import SpikeDetector, Trigger
from clipbot.detector.twitch_api import Helix

log = logging.getLogger(__name__)

CLIP_READY_WAIT_SECONDS = 15     # Twitch needs a moment before the clip exists
CLIP_POLL_TIMEOUT_SECONDS = 60
CHAT_GAP_RESET_SECONDS = 30      # longer silence = Mac slept / disconnected -> relearn baselines

__all__ = ["run_detector"]


async def run_detector(
    cfg: Config,
    *,
    replay_log: Path | None = None,
    replay_video: Path | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    if replay_log is not None:
        await _run_replay(cfg, Path(replay_log), Path(replay_video) if replay_video else None, stop)
    else:
        await _run_live(cfg, stop)


def _allowed_channels(cfg: Config) -> list[str]:
    return [s.twitch_login.lower() for s in cfg.streamers if s.permission is True]


def _new_clip(trig: Trigger) -> Clip:
    return Clip(
        streamer=trig.channel,
        spike_score=trig.zscore,
        chat_sample=trig.chat_sample,
        created_at=datetime.fromtimestamp(trig.ts, timezone.utc),
    )


def _fail(cfg: Config, clip_id: str, reason: str) -> None:
    log.error("clip %s failed: %s", clip_id, reason)
    db.update_status(cfg.db_path, clip_id, ClipStatus.FAILED, reason=reason)


# ---------------------------------------------------------------- replay mode

def parse_log_line(line: str) -> tuple[float, str, str, str] | None:
    """'<unix_ts>\\t<channel>\\t<user>\\t<message>' -> (ts, channel, user, message)."""
    parts = line.rstrip("\n").split("\t", 3)
    if len(parts) != 4:
        return None
    ts, channel, user, text = parts
    try:
        return float(ts), channel.lower(), user, text
    except ValueError:
        return None


async def _run_replay(cfg: Config, log_path: Path, video: Path | None, stop: asyncio.Event | None) -> None:
    """Feed a recorded chat log through the detector. No network at all."""
    allowed = set(_allowed_channels(cfg))
    detectors: dict[str, SpikeDetector] = {}
    log.info("replaying %s (channels with permission: %s)", log_path, sorted(allowed) or "none")

    with log_path.open(encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if stop is not None and stop.is_set():
                log.info("replay stopped early")
                return
            parsed = parse_log_line(line)
            if parsed is None:
                if line.strip():
                    log.warning("%s:%d: skipping malformed line", log_path, n)
                continue
            ts, channel, user, text = parsed
            if channel not in allowed:
                continue
            det = detectors.setdefault(channel, SpikeDetector(channel, cfg.thresholds))
            trig = det.add(ts, user, text)
            if trig:
                await _replay_trigger(cfg, trig, video)
    for det in detectors.values():  # the log ended: judge each channel's last window too
        trig = det.flush(det.current.index * cfg.thresholds.window_seconds if det.current else 0)
        if trig:
            await _replay_trigger(cfg, trig, video)
    log.info("replay finished")


async def _replay_trigger(cfg: Config, trig: Trigger, video: Path | None) -> None:
    log.info("spike in %s at %.0f: z=%.1f msgs=%d chatters=%d hype=%.0f%%", trig.channel, trig.ts,
             trig.zscore, trig.count, trig.unique_chatters, trig.hype_ratio * 100)
    await _save_replay_clip(cfg, trig, video)


async def _save_replay_clip(cfg: Config, trig: Trigger, video: Path | None) -> None:
    clip = _new_clip(trig)
    clip.twitch_clip_id = f"replay-{trig.channel}-{int(trig.ts)}"
    clip.source_url = f"replay://{trig.channel}/{int(trig.ts)}"
    if not db.insert_clip(cfg.db_path, clip):
        return
    if video is None or not video.exists():
        _fail(cfg, clip.id, f"replay_video missing: {video}")
        return
    dest = cfg.raw_dir / f"{clip.id}.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(shutil.copyfile, video, dest)
    db.update_status(cfg.db_path, clip.id, ClipStatus.DOWNLOADED, raw_path=str(dest))


# ---------------------------------------------------------------- live mode

# Channels we record ourselves (see recorder.py). channel -> (recorder, its running task).
_recorders: dict[str, tuple[StreamRecorder, asyncio.Task]] = {}


def _blocked_file(cfg: Config) -> Path:
    return Path(cfg.clips_dir) / "rec" / "blocked.txt"


def blocked_channels(cfg: Config) -> set[str]:
    """Channels Twitch refused to clip for us before (remembered across restarts)."""
    path = _blocked_file(cfg)
    return set(path.read_text().split()) if path.exists() else set()


def remember_blocked(cfg: Config, channel: str) -> None:
    if channel not in blocked_channels(cfg):
        path = _blocked_file(cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(channel + "\n")


def start_recorder(cfg: Config, channel: str) -> StreamRecorder:
    """Start recording a channel's stream (no-op if already recording). Needs a running event loop."""
    if channel not in _recorders:
        rec = StreamRecorder(channel, Path(cfg.clips_dir) / "rec")
        _recorders[channel] = (rec, asyncio.create_task(rec.run(), name=f"recorder-{channel}"))
    return _recorders[channel][0]


async def stop_recorders() -> None:
    tasks = [task for _, task in _recorders.values()]
    _recorders.clear()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def _run_live(cfg: Config, stop: asyncio.Event | None) -> None:
    channels = _allowed_channels(cfg)
    if not channels:
        log.warning("no streamers with permission: true in config, detector has nothing to do")
        return
    helix = Helix(cfg.secrets, env_file=".env" if Path(".env").exists() else None)
    blocked = blocked_channels(cfg)
    for s in cfg.streamers:
        if s.permission is True and (s.record or s.twitch_login in blocked):
            start_recorder(cfg, s.twitch_login)
    watcher = asyncio.create_task(_watch_chat(cfg, helix, channels))
    resumer = asyncio.create_task(resume_unfinished(cfg, helix))
    try:
        if stop is None:
            await watcher
        else:
            await stop.wait()
    finally:
        for task in (watcher, resumer):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass  # expected: we just cancelled it ourselves
        await stop_recorders()
        await helix.aclose()
        log.info("detector stopped")


async def _watch_chat(cfg: Config, helix: Helix, channels: list[str]) -> None:
    detectors = {c: SpikeDetector(c, cfg.thresholds) for c in channels}
    running: set[asyncio.Task] = set()
    last_msg_at: float | None = None
    try:
        async for msg in chat_messages(channels):
            now = time.time()
            if last_msg_at is not None and now - last_msg_at > CHAT_GAP_RESET_SECONDS:
                # The Mac slept or chat dropped: queued messages arrive in one burst that would
                # look like a spike in every channel. Start every baseline from scratch instead.
                log.warning("no chat for %.0fs (Mac asleep or connection lost); resetting all "
                            "baselines, no clips for the next minute", now - last_msg_at)
                detectors = {c: SpikeDetector(c, cfg.thresholds) for c in channels}
            last_msg_at = now
            det = detectors.get(msg.channel)
            if det is None:
                continue
            trig = det.add(time.time(), msg.user, msg.text)
            if trig:
                log.info("spike in %s: z=%.1f msgs=%d chatters=%d hype=%.0f%%", trig.channel,
                         trig.zscore, trig.count, trig.unique_chatters, trig.hype_ratio * 100)
                # clip in the background so we keep reading chat meanwhile
                task = asyncio.create_task(handle_trigger(cfg, helix, trig))
                running.add(task)
                task.add_done_callback(running.discard)
    finally:
        for task in running:
            task.cancel()


async def handle_trigger(cfg: Config, helix: Helix, trig: Trigger) -> None:
    """Spike -> Twitch clip -> mp4 on disk -> status downloaded. Never raises."""
    streamer = cfg.streamer(trig.channel)
    if streamer is None or streamer.permission is not True:
        log.warning("ignoring spike for %s: no permission", trig.channel)
        return

    try:
        user_id = await helix.get_user_id(trig.channel)
        stream = await helix.get_stream(user_id)
    except Exception:
        log.exception("could not check if %s is live, skipping spike", trig.channel)
        return
    if stream is None:
        log.info("%s is offline, skipping spike", trig.channel)
        return
    viewers = stream.get("viewer_count", 0)
    if viewers < streamer.min_viewers:
        log.info("%s has %d viewers (< %d), skipping spike", trig.channel, viewers, streamer.min_viewers)
        return

    clip = _new_clip(trig)
    if not db.insert_clip(cfg.db_path, clip):
        return

    entry = _recorders.get(trig.channel)
    if entry:
        # Twitch refuses to clip this channel, so asking it again only wastes the moment.
        if entry[0].is_recording():
            await _cut_from_recording(cfg, entry[0], clip.id)
        else:
            log.warning("missed a %s spike: its recording is reconnecting", trig.channel)
            _fail(cfg, clip.id, "recorder not running (stream reconnecting), moment missed")
        return

    try:
        twitch_id = await helix.create_clip(user_id)
        db.update_clip(cfg.db_path, clip.id, twitch_clip_id=twitch_id)
        await helix.sleep(CLIP_READY_WAIT_SECONDS)
    except Exception as e:
        log.exception("clipping %s failed", trig.channel)
        _fail(cfg, clip.id, f"{type(e).__name__}: {e}")
        if "not authorized to create clips" in str(e):
            log.warning("Twitch blocks clipping on %s for our account: recording the stream ourselves "
                        "from now on (remembered in %s)", trig.channel, _blocked_file(cfg))
            remember_blocked(cfg, trig.channel)
            start_recorder(cfg, trig.channel)
        return
    await _download_twitch_clip(cfg, helix, clip.id, twitch_id)


async def _cut_from_recording(cfg: Config, rec: StreamRecorder, clip_id: str) -> None:
    """Cut the clip from our own rolling recording instead of asking Twitch. Never raises."""
    try:
        dest = await rec.cut(cfg.raw_dir / f"{clip_id}.mp4")
        db.update_status(cfg.db_path, clip_id, ClipStatus.DOWNLOADED, raw_path=str(dest),
                         source_url=f"https://www.twitch.tv/{rec.channel}")
    except Exception as e:
        log.exception("cutting clip %s from %s recording failed", clip_id, rec.channel)
        _fail(cfg, clip_id, f"{type(e).__name__}: {e}")


async def _download_twitch_clip(cfg: Config, helix: Helix, clip_id: str, twitch_id: str) -> None:
    """Wait for an existing Twitch clip, download it, set status downloaded. Never raises."""
    try:
        info = await helix.wait_for_clip(twitch_id, timeout=CLIP_POLL_TIMEOUT_SECONDS)
        if info is None:
            _fail(cfg, clip_id, f"Twitch clip {twitch_id} never appeared")
            return
        url = info.get("url") or f"https://clips.twitch.tv/{twitch_id}"
        dest = await download_clip(url, cfg.raw_dir / f"{clip_id}.mp4")
        db.update_status(cfg.db_path, clip_id, ClipStatus.DOWNLOADED,
                         raw_path=str(dest), source_url=url, twitch_clip_id=twitch_id)
    except Exception as e:
        log.exception("downloading Twitch clip %s failed", twitch_id)
        _fail(cfg, clip_id, f"{type(e).__name__}: {e}")


async def resume_unfinished(cfg: Config, helix: Helix) -> None:
    """After a crash/restart, finish clips stuck at 'detected' instead of losing them."""
    for clip in db.get_by_status(cfg.db_path, ClipStatus.DETECTED):
        if clip.twitch_clip_id:
            log.info("resuming clip %s (%s, Twitch clip %s) after restart",
                     clip.id, clip.streamer, clip.twitch_clip_id)
            await _download_twitch_clip(cfg, helix, clip.id, clip.twitch_clip_id)
        else:
            _fail(cfg, clip.id, "interrupted before the Twitch clip was created")
