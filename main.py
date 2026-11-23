"""ClipBot entry point.

    python main.py              # live: detector + pipeline worker + review dashboard
    python main.py --dry-run    # replay a recorded chat log + sample video, zero network
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import signal
import socket
import subprocess
import sys
from pathlib import Path

from clipbot import db, janitor, uploads
from clipbot.config import Config, Crop, StreamerConfig, load_config
from clipbot.detector import run_detector
from clipbot.editor import edit_clip
from clipbot.models import ClipStatus
from clipbot.publisher import create_app, queue_for_review
from clipbot.writer import write_clip

log = logging.getLogger("clipbot")

ROOT = Path(__file__).parent
DRY_RUN_DIR = ROOT / "dryrun"
REPLAY_LOG = ROOT / "fixtures" / "chat_replay.log"
SAMPLE_VIDEO = ROOT / "fixtures" / "sample_stream.mp4"
POLL_SECONDS = 2
CLEAN_EVERY_SECONDS = 3600      # janitor: delete videos ClipBot no longer needs, hourly


# ---------- pipeline worker: moves clips along by status ----------

async def process_once(cfg: Config, *, offline_writer: bool = False) -> int:
    """Run every clip waiting at each stage through that stage once. Returns clips handled."""
    handled = 0
    for clip in db.get_by_status(cfg.db_path, ClipStatus.DOWNLOADED):
        await edit_clip(clip.id, cfg)
        handled += 1
    for clip in db.get_by_status(cfg.db_path, ClipStatus.EDITED):
        await write_clip(clip.id, cfg, offline=offline_writer)
        handled += 1
    for clip in db.get_by_status(cfg.db_path, ClipStatus.WRITTEN):
        await queue_for_review(clip.id, cfg)
        handled += 1
    return handled


async def pipeline_worker(cfg: Config, stop: asyncio.Event) -> None:
    last_clean = 0.0
    loop = asyncio.get_running_loop()
    while not stop.is_set():
        try:
            await process_once(cfg)
        except Exception:
            log.exception("pipeline worker error (continuing)")
        if loop.time() - last_clean > CLEAN_EVERY_SECONDS:
            last_clean = loop.time()
            try:
                janitor.clean(cfg)
            except Exception:
                log.exception("janitor error (continuing)")
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
        except asyncio.TimeoutError:
            pass


async def run_dashboard(cfg: Config, host: str, port: int) -> None:
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(create_app(cfg), host=host, port=port, log_level="info",
                                          access_log=sys.stderr.isatty()))   # no per-request lines as a service
    await server.serve()


async def run_live(cfg: Config, host: str, port: int) -> None:
    allowed = [s.twitch_login for s in cfg.streamers if s.permission]
    if not allowed:
        log.warning("no streamers with permission: true in config.yaml, detector has nothing to watch")
    log.info("live mode | watching=%s | auto_post=%s | daily cap=%s | dashboard http://%s:%s",
             allowed, cfg.auto_post, cfg.daily_post_cap, host, port)
    stop = asyncio.Event()
    uploads.resume(cfg)   # finish links/videos that were still queued when ClipBot last stopped
    tasks = [
        asyncio.create_task(run_detector(cfg, stop=stop), name="detector"),
        asyncio.create_task(pipeline_worker(cfg, stop), name="pipeline"),
        asyncio.create_task(run_dashboard(cfg, host, port), name="dashboard"),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if t.exception():
                log.error("task %s crashed: %r", t.get_name(), t.exception())
    finally:
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# ---------- dry run ----------

def _block_network() -> None:
    """Make any real network connection raise, so the dry run proves it's offline."""
    real_connect = socket.socket.connect

    def guarded(self, address):
        if self.family == socket.AF_UNIX:
            return real_connect(self, address)
        raise RuntimeError(f"dry-run: network call blocked -> {address}")

    socket.socket.connect = guarded
    os.environ["HF_HUB_OFFLINE"] = "1"  # faster-whisper must use the cached model


def dry_run_config(base: Config) -> Config:
    DRY_RUN_DIR.mkdir(exist_ok=True)
    cfg = dataclasses.replace(
        base,
        streamers=[StreamerConfig("allowed_streamer", permission=True, facecam=Crop(1440, 780, 480, 300))],
        db_path=str(DRY_RUN_DIR / "dryrun.db"),
        clips_dir=str(DRY_RUN_DIR / "clips"),
        kill_switch_path=str(DRY_RUN_DIR / "KILL"),
        auto_post=False,
    )
    return cfg


async def run_dry(base: Config) -> bool:
    shutil.rmtree(DRY_RUN_DIR, ignore_errors=True)
    cfg = dry_run_config(base)
    db.init_db(cfg.db_path)
    cfg.raw_dir.mkdir(parents=True, exist_ok=True)
    cfg.edited_dir.mkdir(parents=True, exist_ok=True)
    _block_network()

    log.info("dry run: replaying %s with %s", REPLAY_LOG.name, SAMPLE_VIDEO.name)
    await run_detector(cfg, replay_log=REPLAY_LOG, replay_video=SAMPLE_VIDEO)
    for _ in range(10):  # each pass moves clips one stage; guard against a stuck clip looping forever
        if not await process_once(cfg, offline_writer=True):
            break

    print("\n===== DRY RUN RESULT =====")
    ok = False
    with db.connect(cfg.db_path) as conn:
        rows = conn.execute("SELECT id FROM clips ORDER BY created_at").fetchall()
    for (clip_id,) in rows:
        c = db.get_clip(cfg.db_path, clip_id)
        print(f"clip {c.id} | {c.streamer} | status={c.status.value} | spike={c.spike_score:.1f} "
              f"| virality={c.virality_score} | chat_lines={len(c.chat_sample)}")
        print(f"  title:      {c.title}")
        print(f"  caption:    {c.caption}")
        print(f"  reason:     {c.reason}")
        print(f"  transcript: {c.transcript}")
        if c.edited_path:
            probe = subprocess.run(
                [_ffprobe(), "-v", "error", "-show_entries",
                 "stream=codec_type,codec_name,width,height:format=duration", "-of", "compact", c.edited_path],
                capture_output=True, text=True,
            )
            print("  ffprobe:\n    " + probe.stdout.strip().replace("\n", "\n    "))
        ok = ok or c.status is ClipStatus.PENDING_REVIEW
    print(f"clips: {len(rows)} | reached pending_review: {ok}")
    print("==========================")
    return ok


def single_instance_lock():
    """Exit if another live ClipBot is already running (two bots = double clips and uploads).
    The OS releases the lock automatically when this process exits, even after a crash."""
    import fcntl

    handle = open(ROOT / "logs" / "clipbot.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("ClipBot is already running. Stop the other one first (Ctrl+C in its window).")
    handle.write(str(os.getpid()))
    handle.flush()
    return handle  # keep a reference so the lock stays held


def _ffprobe() -> str:
    full = Path("/opt/homebrew/opt/ffmpeg-full/bin/ffprobe")
    return os.environ.get("FFPROBE_BIN") or (str(full) if full.exists() else "ffprobe")


def _stop_on_sigterm(signum, frame) -> None:
    raise KeyboardInterrupt


def main() -> None:
    p = argparse.ArgumentParser(description="ClipBot: Twitch spikes -> vertical shorts -> review queue")
    p.add_argument("--config", default="config.yaml")
    p.add_argument("--dry-run", action="store_true", help="replay fixtures end to end with no network")
    p.add_argument("--host", default="127.0.0.1", help="dashboard host (0.0.0.0 to open it on your phone)")
    p.add_argument("--port", type=int, default=8000)
    args = p.parse_args()

    Path("logs").mkdir(exist_ok=True)
    # 5 MB per file, 5 old files kept, then the oldest is deleted
    handlers = [RotatingFileHandler("logs/clipbot.log", maxBytes=5_000_000, backupCount=5)]
    if sys.stderr.isatty():   # in a terminal also print it; as a background service only the file
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        handlers=handlers)
    cfg = load_config(args.config)

    if args.dry_run:
        raise SystemExit(0 if asyncio.run(run_dry(cfg)) else 1)

    lock = single_instance_lock()
    # macOS stops a background service with SIGTERM: shut down cleanly, exactly like Ctrl+C
    # (stops the stream recorders too, instead of leaving ffmpeg running).
    signal.signal(signal.SIGTERM, _stop_on_sigterm)
    if cfg.keep_awake and shutil.which("caffeinate"):
        # Keep the Mac from sleeping while ClipBot runs (lid closed still sleeps). -w: caffeinate
        # ends by itself when this process does, even after a crash.
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        log.info("keeping the Mac awake while ClipBot runs (keep_awake in config.yaml)")
    db.init_db(cfg.db_path)
    cfg.raw_dir.mkdir(parents=True, exist_ok=True)
    cfg.edited_dir.mkdir(parents=True, exist_ok=True)
    try:
        asyncio.run(run_live(cfg, args.host, args.port))
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        lock.close()  # releases the single-instance lock


if __name__ == "__main__":
    main()
