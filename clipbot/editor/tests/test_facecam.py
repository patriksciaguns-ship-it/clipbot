"""Facecam guard: a crop with no face falls back to the blurred layout and is flagged."""
import pytest

from clipbot import editor
from clipbot.config import Crop
from clipbot.editor import facecam, ffmpeg


def test_record_counts_misses_and_clears_on_a_face(tmp_path):
    d = str(tmp_path)
    facecam.record(d, "zack", False)
    facecam.record(d, "zack", False)
    facecam.record(d, "kai", True)                 # never missed: nothing written for it
    assert facecam.warnings(d)["zack"]["misses"] == 2 and "kai" not in facecam.warnings(d)
    facecam.record(d, "zack", True)
    assert facecam.warnings(d) == {}


def test_broken_warnings_file_is_ignored(tmp_path):
    (tmp_path / "facecam_warnings.json").write_text("{not json")
    assert facecam.warnings(str(tmp_path)) == {}
    facecam.record(str(tmp_path), "zack", False)
    assert facecam.warnings(str(tmp_path))["zack"]["misses"] == 1


@pytest.mark.parametrize("has_face, expect_crop", [(False, False), (True, True), (None, True)])
async def test_render_uses_crop_only_when_face_found(cfg, tmp_path, monkeypatch, has_face, expect_crop):
    async def probe(src):
        return ffmpeg.VideoInfo(1920, 1080, 20.0, has_audio=False)
    async def check(*a, **k):
        return has_face
    graphs = []
    def graph(w, h, crop, ass, audio):
        graphs.append(crop)
        return "g"
    async def run(*a, **k):
        return ""
    monkeypatch.setattr(ffmpeg, "check_subtitles_filter", lambda: None)
    monkeypatch.setattr(ffmpeg, "probe", probe)
    monkeypatch.setattr(ffmpeg, "build_filtergraph", graph)
    monkeypatch.setattr(ffmpeg, "run", run)
    monkeypatch.setattr(facecam, "crop_has_face", check)
    src = tmp_path / "raw.mp4"
    src.write_bytes(b"x")
    await editor._render("c1", src, "allowed_streamer", cfg)
    assert (graphs[0] is not None) == expect_crop
    assert ("allowed_streamer" in facecam.warnings(cfg.clips_dir)) == (has_face is False)


def test_guard_is_available_here():
    """The YuNet model ships in the repo; OpenCV comes from requirements.txt."""
    assert facecam.MODEL.exists()
    pytest.importorskip("cv2")
    assert facecam.available()


async def test_no_face_in_a_test_pattern(tmp_path):
    pytest.importorskip("cv2")
    src = tmp_path / "pattern.mp4"
    await ffmpeg.run([ffmpeg.ffmpeg_bin(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=30",
                      "-t", "3", "-pix_fmt", "yuv420p", str(src)])
    info = await ffmpeg.probe(src)
    assert await facecam.crop_has_face(src, Crop(0, 0, 480, 360), info, 0, info.duration) is False


@pytest.mark.parametrize("score, strong_before, expected", [
    (0.9, False, True),      # confident face: crop is right
    (0.48, True, True),      # head turned (side profile), but this crop had a clear face recently
    (0.48, False, False),    # weak face and no history: could be a GTA face in the wrong spot
    (0.0, True, False),      # nothing at all
    (None, False, None),     # couldn't check
])
async def test_weak_faces_count_only_after_a_strong_one(tmp_path, monkeypatch, score, strong_before, expected):
    async def fake_score(*a):
        return score
    monkeypatch.setattr(facecam, "best_face_score", fake_score)
    crop = Crop(1600, 380, 320, 288)
    if strong_before:
        facecam._remember_strong(str(tmp_path), "quin69|1600,380,320,288")
    info = ffmpeg.VideoInfo(1920, 1080, 30.0, True)
    got = await facecam.crop_has_face(tmp_path / "x.mp4", crop, info, 0, 30, clips_dir=str(tmp_path), streamer="quin69")
    assert got is expected


async def test_remeasured_crop_starts_without_trust(tmp_path, monkeypatch):
    async def weak(*a):
        return 0.48
    monkeypatch.setattr(facecam, "best_face_score", weak)
    facecam._remember_strong(str(tmp_path), "quin69|0,0,384,286")          # the OLD crop was trusted
    info = ffmpeg.VideoInfo(1920, 1080, 30.0, True)
    got = await facecam.crop_has_face(tmp_path / "x.mp4", Crop(1600, 380, 320, 288), info, 0, 30,
                                      clips_dir=str(tmp_path), streamer="quin69")
    assert got is False
