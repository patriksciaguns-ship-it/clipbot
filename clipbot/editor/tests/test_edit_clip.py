"""End-to-end: real ffmpeg + real whisper on fixtures/sample_stream.mp4."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from clipbot import db
from clipbot.config import Config
from clipbot.editor import edit_clip, ffmpeg
from clipbot.models import Clip, ClipStatus

SAMPLE = Path(__file__).resolve().parents[3] / "fixtures" / "sample_stream.mp4"


def _ffmpeg_ready() -> bool:
    try:
        ffmpeg.check_subtitles_filter()
        return True
    except Exception:
        return False


needs_ffmpeg = pytest.mark.skipif(not (_ffmpeg_ready() and SAMPLE.exists()),
                                  reason="needs ffmpeg with libass (brew install ffmpeg-full) and the sample video")


@pytest.fixture
def cfg_no_crop(cfg):
    """Same as the shared cfg, but allowed_streamer has no facecam -> blurred layout."""
    for s in cfg.streamers:
        s.facecam = None
    return cfg


def _add_clip(cfg: Config, raw_path, status=ClipStatus.DOWNLOADED) -> str:
    clip = Clip(streamer="allowed_streamer", raw_path=str(raw_path), status=status)
    assert db.insert_clip(cfg.db_path, clip)
    return clip.id


def _probe(path) -> dict:
    out = subprocess.run(
        [ffmpeg.ffprobe_bin(), "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out)


def _check_output(cfg: Config, clip_id: str):
    clip = db.get_clip(cfg.db_path, clip_id)
    assert clip.status == ClipStatus.EDITED
    assert clip.edited_path == str((cfg.edited_dir / f"{clip_id}.mp4").resolve())
    assert "clip it" in clip.transcript.lower()

    info = _probe(clip.edited_path)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    audio = next(s for s in info["streams"] if s["codec_type"] == "audio")
    assert (video["width"], video["height"]) == (1080, 1920)
    assert video["codec_name"] == "h264"
    assert audio["codec_name"] == "aac"
    duration = float(info["format"]["duration"])
    assert duration <= 45.5
    assert duration < 20 - 1.0      # the ~1.5s of leading silence was trimmed


@needs_ffmpeg
async def test_edit_clip_facecam_layout(cfg, tmp_path):
    # Copy into a folder with a space in its name: paths like ".../Claude code/..." must work.
    raw = tmp_path / "raw clips" / "sample.mp4"
    raw.parent.mkdir()
    shutil.copy(SAMPLE, raw)
    clip_id = _add_clip(cfg, raw)

    assert await edit_clip(clip_id, cfg) == ClipStatus.EDITED
    _check_output(cfg, clip_id)


@needs_ffmpeg
async def test_edit_clip_blurred_layout(cfg_no_crop):
    clip_id = _add_clip(cfg_no_crop, SAMPLE)
    assert await edit_clip(clip_id, cfg_no_crop) == ClipStatus.EDITED
    _check_output(cfg_no_crop, clip_id)


async def test_missing_raw_file_fails(cfg, tmp_path):
    clip_id = _add_clip(cfg, tmp_path / "nope.mp4")
    assert await edit_clip(clip_id, cfg) == ClipStatus.FAILED
    assert db.get_clip(cfg.db_path, clip_id).status == ClipStatus.FAILED


async def test_unknown_clip_fails(cfg):
    assert await edit_clip("does_not_exist", cfg) == ClipStatus.FAILED


async def test_wrong_status_fails_without_touching_row(cfg):
    clip_id = _add_clip(cfg, SAMPLE, status=ClipStatus.EDITED)
    assert await edit_clip(clip_id, cfg) == ClipStatus.FAILED
    assert db.get_clip(cfg.db_path, clip_id).status == ClipStatus.EDITED


async def test_broken_video_fails(cfg, tmp_path):
    raw = tmp_path / "broken.mp4"
    raw.write_bytes(b"not a video")
    clip_id = _add_clip(cfg, raw)
    assert await edit_clip(clip_id, cfg) == ClipStatus.FAILED
    assert db.get_clip(cfg.db_path, clip_id).status == ClipStatus.FAILED
