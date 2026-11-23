"""Record a live stream into a short rolling buffer, so ClipBot can cut clips itself.

Used for channels where Twitch won't let our account create clips ("User not authorized to
create clips": sub-only / VIP-only clipping). Instead of asking Twitch, we keep the last minute of
the stream on disk and cut the clip from that when chat spikes.

How it works:
  yt-dlp -g        -> the stream's live HLS URL (720p, ~3 Mbps)
  ffmpeg segment   -> 5s .ts files seg0..seg11, overwritten in a loop (= last 60s, ~25 MB)
  cut()            -> waits for the reaction to finish, joins the newest segments into one mp4
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path

log = logging.getLogger(__name__)

SEGMENT_SECONDS = 5
SEGMENTS_KEPT = 12                 # 12 x 5s = last 60 seconds
CLIP_SECONDS = 35                  # how much to cut (editor trims dead air and caps at 45s)
AFTER_TRIGGER_WAIT = 6             # chat reacts AFTER the moment; also record the aftermath
MAX_HEIGHT = 720                   # 720p keeps bandwidth ~3 Mbps per channel
OFFLINE_RETRY_SECONDS = 120        # how often to check if an offline channel went live
RESTART_DELAY_SECONDS = 5          # ffmpeg exits when the stream URL expires; reconnect quickly
FRESH_SECONDS = 15                 # newest segment older than this = not actually recording
STALL_SECONDS = 30                 # ffmpeg alive but no new video this long = frozen, restart it
STALL_CHECK_SECONDS = 5


def _bin(name: str) -> str:
    full = Path(f"/opt/homebrew/opt/ffmpeg-full/bin/{name}")
    return os.environ.get(f"{name.upper()}_BIN") or (str(full) if full.exists() else shutil.which(name) or name)


def _ytdlp() -> str:
    return shutil.which("yt-dlp") or str(Path(os.sys.executable).parent / "yt-dlp")


class StreamRecorder:
    def __init__(self, channel: str, rec_root: Path):
        self.channel = channel
        self.dir = Path(rec_root) / channel
        self.dir.mkdir(parents=True, exist_ok=True)
        self._proc: asyncio.subprocess.Process | None = None

    # ---------- recording loop ----------

    async def run(self) -> None:
        """Keep recording while the channel is live. Runs until cancelled. Never raises."""
        log.info("recorder %s: started (rolling %ds buffer in %s)", self.channel,
                 SEGMENT_SECONDS * SEGMENTS_KEPT, self.dir)
        try:
            while True:
                try:
                    url = await self._stream_url()
                    if url is None:
                        await asyncio.sleep(OFFLINE_RETRY_SECONDS)
                        continue
                    await self._record(url)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("recorder %s: error, retrying", self.channel)
                await asyncio.sleep(RESTART_DELAY_SECONDS)
        finally:
            await self.stop()

    async def _stream_url(self) -> str | None:
        proc = await asyncio.create_subprocess_exec(
            _ytdlp(), "-q", "-g", "-f", f"best[height<={MAX_HEIGHT}]/best",
            f"https://www.twitch.tv/{self.channel}",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
        if proc.returncode != 0:
            msg = err.decode(errors="replace").strip().splitlines()[-1:] or ["?"]
            if "not currently live" in msg[0]:
                log.debug("recorder %s: offline", self.channel)
            else:
                log.warning("recorder %s: no stream URL: %s", self.channel, msg[0][:200])
            return None
        return out.decode().strip().splitlines()[-1]

    async def _record(self, url: str) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            _bin("ffmpeg"), "-v", "error", "-i", url, "-c", "copy",
            "-f", "segment", "-segment_time", str(SEGMENT_SECONDS),
            "-segment_wrap", str(SEGMENTS_KEPT), "-reset_timestamps", "1",
            str(self.dir / "seg%d.ts"),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        log.info("recorder %s: recording", self.channel)
        # A stalled stream (Wi-Fi drop, Twitch hiccup) can leave ffmpeg running forever without
        # writing anything. Watch the buffer and kill ffmpeg when it freezes so run() reconnects.
        started = time.time()
        finished = asyncio.ensure_future(self._proc.communicate())
        try:
            while not finished.done():
                await asyncio.wait({finished}, timeout=STALL_CHECK_SECONDS)
                if not finished.done() and self._stalled_since(started) > STALL_SECONDS:
                    log.warning("recorder %s: no new video for %ds, restarting ffmpeg",
                                self.channel, STALL_SECONDS)
                    self._proc.kill()
            _, err = await finished
        finally:
            if not finished.done():
                finished.cancel()
        code, self._proc = self._proc.returncode, None
        log.info("recorder %s: ffmpeg stopped (exit %s) %s", self.channel, code,
                 err.decode(errors="replace").strip()[-200:])

    async def stop(self) -> None:
        if self._proc and self._proc.returncode is None:
            self._proc.kill()
            await self._proc.wait()
        self._proc = None

    # ---------- cutting a clip ----------

    def segments(self) -> list[Path]:
        """Buffer segments, oldest first."""
        return sorted(self.dir.glob("seg*.ts"), key=lambda p: p.stat().st_mtime)

    def _stalled_since(self, started: float) -> float:
        """Seconds since ffmpeg last wrote video (counting from `started` if it hasn't yet)."""
        segs = self.segments()
        last = max(started, segs[-1].stat().st_mtime) if segs else started
        return time.time() - last

    def is_recording(self) -> bool:
        segs = self.segments()
        return bool(segs) and time.time() - segs[-1].stat().st_mtime < FRESH_SECONDS

    async def cut(self, dest: Path, seconds: int = CLIP_SECONDS) -> Path:
        """Wait for the aftermath, then join the newest segments into dest (mp4)."""
        await asyncio.sleep(AFTER_TRIGGER_WAIT)
        oldest_allowed = time.time() - SEGMENT_SECONDS * SEGMENTS_KEPT
        segs = [s for s in self.segments() if s.stat().st_mtime >= oldest_allowed]
        wanted = -(-seconds // SEGMENT_SECONDS) + 1          # ceil + the one still being written
        segs = segs[-wanted:]
        if not segs:
            raise RuntimeError(f"recorder {self.channel}: buffer is empty")

        dest.parent.mkdir(parents=True, exist_ok=True)
        listing = dest.with_suffix(".txt")
        listing.write_text("".join(f"file '{s.resolve()}'\n" for s in segs))
        try:
            proc = await asyncio.create_subprocess_exec(
                _bin("ffmpeg"), "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
                "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(dest),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, err = await proc.communicate()
        finally:
            listing.unlink(missing_ok=True)
        if proc.returncode != 0 or not dest.exists():
            raise RuntimeError(f"recorder {self.channel}: cut failed: {err.decode(errors='replace')[-300:]}")
        log.info("recorder %s: cut %d segments -> %s", self.channel, len(segs), dest)
        return dest
