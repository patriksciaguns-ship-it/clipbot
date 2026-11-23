"""Editor stage: downloaded raw clip -> vertical 1080x1920 mp4 with burned-in captions.

    status downloaded --edit_clip()--> status edited (edited_path, transcript)  or  failed
"""
from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path

from clipbot import db
from clipbot.config import Config
from clipbot.editor import captions, facecam, ffmpeg
from clipbot.models import ClipStatus

log = logging.getLogger(__name__)

__all__ = ["edit_clip"]


async def edit_clip(clip_id: str, cfg: Config) -> ClipStatus:
    clip = db.get_clip(cfg.db_path, clip_id)
    if clip is None:
        log.error("edit_clip: clip %s not found", clip_id)
        return ClipStatus.FAILED
    if clip.status != ClipStatus.DOWNLOADED:
        # Don't touch the row: it belongs to whichever stage owns that status.
        log.error("edit_clip: clip %s has status %s, expected downloaded", clip_id, clip.status.value)
        return ClipStatus.FAILED
    if not clip.raw_path or not Path(clip.raw_path).is_file():
        log.error("edit_clip: clip %s raw file missing: %r", clip_id, clip.raw_path)
        db.update_status(cfg.db_path, clip_id, ClipStatus.FAILED)
        return ClipStatus.FAILED

    try:
        out_path, transcript = await _render(clip_id, Path(clip.raw_path), clip.streamer, cfg)
    except Exception:
        log.exception("edit_clip: clip %s failed", clip_id)
        db.update_status(cfg.db_path, clip_id, ClipStatus.FAILED)
        return ClipStatus.FAILED

    db.update_status(cfg.db_path, clip_id, ClipStatus.EDITED,
                     edited_path=str(out_path), transcript=transcript)
    return ClipStatus.EDITED


async def _render(clip_id: str, src: Path, streamer: str, cfg: Config) -> tuple[Path, str]:
    await asyncio.to_thread(ffmpeg.check_subtitles_filter)
    src = src.resolve()
    info = await ffmpeg.probe(src)

    # 1. Trim dead air at the start, cap the length.
    start = await ffmpeg.detect_leading_silence(src) if info.has_audio else 0.0
    duration = min(info.duration - start, ffmpeg.MAX_DURATION)
    if duration <= 0.5:
        raise ValueError(f"clip too short after trimming ({info.duration:.1f}s, trim {start:.1f}s)")
    log.info("clip %s: %.1fs source, trimming %.2fs, output %.1fs", clip_id, info.duration, start, duration)

    streamer_cfg = cfg.streamer(streamer)
    crop = streamer_cfg.facecam if streamer_cfg else None
    if crop:
        # Streamers move their cam: never put browser or gameplay where the face should be.
        has_face = await facecam.crop_has_face(src, crop, info, start, duration,
                                               clips_dir=cfg.clips_dir, streamer=streamer)
        if has_face is not None:
            facecam.record(cfg.clips_dir, streamer, has_face)
        if has_face is False:
            log.warning("clip %s: no face in %s's facecam crop, using the blurred layout "
                        "(re-measure with scripts/check_facecams.py if this keeps happening)", clip_id, streamer)
            crop = None

    cfg.edited_dir.mkdir(parents=True, exist_ok=True)
    out_path = (cfg.edited_dir / f"{clip_id}.mp4").resolve()

    with tempfile.TemporaryDirectory(prefix="clipbot_edit_") as work:
        work_dir = Path(work)

        # 2. Transcribe exactly the trimmed segment, so word times line up with the output.
        transcript, words = "", []
        if info.has_audio:
            wav = work_dir / "audio.wav"
            await ffmpeg.run(ffmpeg.build_extract_audio_command(src, wav, start, duration))
            transcript, words = await asyncio.to_thread(captions.transcribe, wav)
        log.info("clip %s: transcript has %d words", clip_id, len(words))

        # 3. Captions. ffmpeg runs with cwd=work_dir and gets a plain filename, so paths with
        #    spaces/colons never need filter escaping.
        ass_name = None
        if words:
            ass_name = "captions.ass"
            (work_dir / ass_name).write_text(captions.build_ass(words), encoding="utf-8")

        # 4. Render.
        graph = ffmpeg.build_filtergraph(info.width, info.height, crop, ass_name, info.has_audio)
        await ffmpeg.run(ffmpeg.build_edit_command(src, out_path, start, duration, graph), cwd=work_dir)

    return out_path, transcript
