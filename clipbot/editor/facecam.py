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
SAMPLES = 8                 # frames checked per clip, spread over the clip (ads/cutaways happen)
STRONG = 0.6                # YuNet confidence that settles it: the crop shows a face
WEAK = 0.35                 # side profiles with a headset mic score here; so do some GTA faces, so a
                            # weak face only counts if this crop had a strong one recently
TRUST_HOURS = 6
MIN_FACE_SHARE = 0.15       # face height must be >= this share of the crop height (skips tiny game faces)
DETECT_WIDTH = 320          # crops are shrunk to this width before detecting (fast, still accurate)

_lock = threading.Lock()    # one detector per process; OpenCV objects aren't thread-safe


def available() -> bool:
    try:
        import cv2  # noqa: F401
    except ImportError:
        return False
    return MODEL.exists()


def _best_face(png: bytes) -> float:
    """Highest confidence of a real-size face in one PNG image (0 if none)."""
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
        detector = cv2.FaceDetectorYN.create(str(MODEL), "", (w, h), WEAK)
        _, faces = detector.detect(img)
    if faces is None:
        return 0.0
    min_h = MIN_FACE_SHARE * h
    return max((float(f[14]) for f in faces if f[3] >= min_h), default=0.0)


async def _crop_frame(src: Path, t: float, c: Crop) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg.ffmpeg_bin(), "-v", "error", "-ss", f"{t:.2f}", "-i", str(src), "-frames:v", "1",
        "-vf", f"crop={c.w}:{c.h}:{c.x}:{c.y}", "-f", "image2pipe", "-vcodec", "png", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, _ = await asyncio.wait_for(proc.communicate(), 30)
    return out


async def best_face_score(src: Path, crop: Crop, info: ffmpeg.VideoInfo, start: float,
                          duration: float) -> float | None:
    """Best face confidence in the crop over SAMPLES frames (0 = none), None = couldn't check."""
    if not available():
        return None
    c = ffmpeg.clamp_crop(crop, info.width, info.height)
    best = 0.0
    try:
        for i in range(SAMPLES):
            t = start + duration * (i + 0.5) / SAMPLES
            png = await _crop_frame(src, t, c)
            if png:
                best = max(best, await asyncio.to_thread(_best_face, png))
            if best >= STRONG:
                break
        return best
    except Exception as e:
        log.warning("facecam: could not check %s (%s), using the crop as configured", src, e)
        return None


async def crop_has_face(src: Path, crop: Crop, info: ffmpeg.VideoInfo, start: float, duration: float,
                        *, clips_dir: str | None = None, streamer: str = "") -> bool | None:
    """True = use the crop, False = no face (use the blurred layout), None = couldn't check.
    With clips_dir, remembers strong faces so a weak one (head turned) still counts for a while."""
    score = await best_face_score(src, crop, info, start, duration)
    if score is None:
        return None
    key = f"{streamer}|{crop.x},{crop.y},{crop.w},{crop.h}"   # a re-measured crop starts fresh
    if score >= STRONG:
        if clips_dir:
            _remember_strong(clips_dir, key)
        return True
    if score >= WEAK and clips_dir and _recently_strong(clips_dir, key):
        return True
    return False


def _seen_file(clips_dir: str) -> Path:
    return Path(clips_dir) / "facecam_seen.json"


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text()) if path.exists() else {}
    except Exception:
        return {}


def _remember_strong(clips_dir: str, key: str) -> None:
    path = _seen_file(clips_dir)
    data = _load(path)
    data[key] = datetime.now(timezone.utc).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1))


def _recently_strong(clips_dir: str, key: str) -> bool:
    seen = _load(_seen_file(clips_dir)).get(key)
    if not seen:
        return False
    age = datetime.now(timezone.utc) - datetime.fromisoformat(seen)
    return age.total_seconds() < TRUST_HOURS * 3600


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
