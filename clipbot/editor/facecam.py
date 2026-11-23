"""Facecam guard: make sure the configured facecam crop really shows a face before using it.

Streamers move their webcam (zackrawrr went from top-left to bottom-left), and a stale crop puts
a chunk of browser or gameplay where the face should be, which ruins the clip. Before the
facecam layout is used, a few frames of the crop are checked with OpenCV's YuNet face detector.
No face in any of them -> the clip uses the blurred-background layout instead, and the streamer
is flagged on the dashboard's Report page so the crop can be re-measured.

If OpenCV or the model is missing, the guard says "unknown" and the crop is used as before.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

from clipbot.config import Crop
from clipbot.editor import ffmpeg

log = logging.getLogger(__name__)

MODEL = Path(__file__).parent / "models" / "face_detection_yunet_2023mar.onnx"
SAMPLES = 5                 # frames checked per clip, spread over the clip
MIN_SCORE = 0.6             # YuNet confidence
MIN_FACE_SHARE = 0.15       # face height must be >= this share of the crop height (skips tiny game faces)
DETECT_WIDTH = 320          # crops are shrunk to this width before detecting (fast, still accurate)

_lock = threading.Lock()    # one detector per process; OpenCV objects aren't thread-safe


def available() -> bool:
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False
    return MODEL.exists()


def _faces_in_png(png: bytes, crop_h: int) -> int:
    """Number of real-size faces in one PNG image."""
    import cv2
    import numpy as np

    img = cv2.imdecode(np.frombuffer(png, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return 0
    h, w = img.shape[:2]
    scale = DETECT_WIDTH / w if w > DETECT_WIDTH else 1.0
    if scale != 1.0:
        img = cv2.resize(img, (round(w * scale), round(h * scale)))
    h, w = img.shape[:2]
    with _lock:
        detector = cv2.FaceDetectorYN.create(str(MODEL), "", (w, h), MIN_SCORE)
        _, faces = detector.detect(img)
    if faces is None:
        return 0
    min_h = MIN_FACE_SHARE * h
    return sum(1 for f in faces if f[3] >= min_h)


async def _crop_frame(src: Path, t: float, c: Crop) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg.ffmpeg_bin(), "-v", "error", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
        "-vf", f"crop={c.w}:{c.h}:{c.x}:{c.y}", "-f", "image2pipe", "-vcodec", "png", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, _ = await asyncio.wait_for(proc.communicate(), 30)
    return out


async def crop_has_face(src: Path, crop: Crop, info: ffmpeg.VideoInfo, start: float, duration: float) -> bool | None:
    """True = a face is in the crop, False = none in any sampled frame, None = couldn't check."""
    if not available():
        return None
    c = ffmpeg.clamp_crop(crop, info.width, info.height)
    try:
        for i in range(SAMPLES):
            t = start + duration * (i + 0.5) / SAMPLES
            png = await _crop_frame(src, t, c)
            if png and await asyncio.to_thread(_faces_in_png, png, c.h):
                return True
        return False
    except Exception as e:
        log.warning("facecam: could not check %s (%s), using the crop as configured", src, e)
        return None


# ---------- remembering misses for the dashboard ----------

def _file(clips_dir: str) -> Path:
    return Path(clips_dir) / "facecam_warnings.json"


def record(clips_dir: str, streamer: str, ok: bool) -> None:
    """Count clips per streamer where the crop had no face (reset when a face is found again)."""
    path = _file(clips_dir)
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
    except Exception:
        data = {}
    if ok:
        if streamer not in data:
            return
        data.pop(streamer)
    else:
        entry = data.setdefault(streamer, {"misses": 0})
        entry["misses"] += 1
        entry["last"] = datetime.now(timezone.utc).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1))


def warnings(clips_dir: str) -> dict[str, dict]:
    path = _file(clips_dir)
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except Exception:
        return {}
