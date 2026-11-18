from pathlib import Path

from clipbot import db
from clipbot.detector import run_detector
from clipbot.models import ClipStatus

FIXTURE = Path(__file__).resolve().parents[3] / "fixtures" / "chat_replay.log"


def all_clips(cfg):
    return [c for s in ClipStatus for c in db.get_by_status(cfg.db_path, s)]


async def test_replay_end_to_end(cfg, tmp_path):
    video = tmp_path / "dummy.mp4"
    video.write_bytes(b"not really a video")

    await run_detector(cfg, replay_log=FIXTURE, replay_video=video)

    clips = all_clips(cfg)
    assert len(clips) == 1
    clip = clips[0]
    assert clip.status == ClipStatus.DOWNLOADED
    assert clip.streamer == "allowed_streamer"
    assert Path(clip.raw_path) == cfg.raw_dir / f"{clip.id}.mp4"
    assert Path(clip.raw_path).read_bytes() == b"not really a video"
    assert len(clip.chat_sample) == 30
    assert clip.spike_score > cfg.thresholds.spike_zscore
    assert clip.twitch_clip_id.startswith("replay-allowed_streamer-")


async def test_replay_twice_is_deduped(cfg, tmp_path):
    video = tmp_path / "dummy.mp4"
    video.write_bytes(b"x")
    await run_detector(cfg, replay_log=FIXTURE, replay_video=video)
    await run_detector(cfg, replay_log=FIXTURE, replay_video=video)
    assert len(all_clips(cfg)) == 1


async def test_replay_without_video_marks_failed(cfg):
    await run_detector(cfg, replay_log=FIXTURE, replay_video=None)
    clips = all_clips(cfg)
    assert len(clips) == 1
    assert clips[0].status == ClipStatus.FAILED
    assert "replay_video" in clips[0].reason


async def test_streamer_without_permission_is_ignored(cfg, tmp_path):
    # same hype pattern, but only for the channel without permission
    lines = [f"{1000 + i * 2.5:.1f}\tno_permission\tviewer{i % 10}\thello" for i in range(120)]
    lines += [f"{1300 + i * 0.2:.1f}\tno_permission\tfan{i}\tKEKW CLIP IT" for i in range(40)]
    log_file = tmp_path / "chat.log"
    log_file.write_text("\n".join(lines) + "\n")
    video = tmp_path / "dummy.mp4"
    video.write_bytes(b"x")

    await run_detector(cfg, replay_log=log_file, replay_video=video)
    assert all_clips(cfg) == []

    # sanity check: the exact same chat DOES trigger once the streamer is allowed
    cfg.streamer("no_permission").permission = True
    await run_detector(cfg, replay_log=log_file, replay_video=video)
    assert len(all_clips(cfg)) == 1
