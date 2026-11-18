"""Downloads a Twitch clip with the yt-dlp command-line tool."""
from __future__ import annotations

import asyncio
import logging
import shutil
import sys
from pathlib import Path

log = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT_SECONDS = 180


class DownloadError(Exception):
    pass


def _yt_dlp_path() -> str:
    # Prefer the one on PATH, else the one installed next to this Python (the venv).
    found = shutil.which("yt-dlp")
    if found:
        return found
    local = Path(sys.executable).parent / "yt-dlp"
    if local.exists():
        return str(local)
    raise DownloadError("yt-dlp not found; run `pip install -r requirements.txt`")


async def download_clip(url: str, dest: Path) -> Path:
    """Download `url` to `dest` (an .mp4 path). Raises DownloadError on failure."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    proc = await asyncio.create_subprocess_exec(
        _yt_dlp_path(), "--quiet", "--no-progress", "--no-playlist",
        "-f", "best[ext=mp4]/best", "-o", str(dest), url,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), DOWNLOAD_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise DownloadError(f"yt-dlp timed out after {DOWNLOAD_TIMEOUT_SECONDS}s for {url}")

    if proc.returncode != 0:
        raise DownloadError(f"yt-dlp exit {proc.returncode}: {stderr.decode(errors='replace')[-300:]}")
    if not dest.exists() or dest.stat().st_size == 0:
        raise DownloadError(f"yt-dlp finished but {dest} is missing or empty")
    log.info("downloaded %s -> %s", url, dest)
    return dest
