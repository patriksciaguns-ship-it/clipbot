"""Multiple YouTube channels: routing by streamer, per-channel caps, legacy posts."""
from datetime import timedelta

from clipbot import db
from clipbot.config import StreamerConfig, YouTubeChannel
from clipbot.models import Clip, ClipStatus, utcnow
from clipbot.publisher import publish, safety


def setup_channels(cfg, tmp_path):
    cfg.streamers += [StreamerConfig("streamer_b", permission=True), StreamerConfig("streamer_c", permission=True)]
    cfg.youtube_channels = [
        YouTubeChannel("a", token_file=str(tmp_path / "a.json"), daily_cap=1, streamers=["allowed_streamer"]),
        YouTubeChannel("b", token_file=str(tmp_path / "b.json"), daily_cap=2, streamers=["Streamer_B"]),
        YouTubeChannel("rest", token_file=str(tmp_path / "rest.json"), daily_cap=5),
    ]
    cfg.daily_post_cap = 50
    for ch in cfg.youtube_channels:
        (tmp_path / f"{ch.name}.json").write_text("{}")  # fake login


_made = [0]


def approved(cfg, streamer):
    _made[0] += 1  # spread clips 2 minutes apart so the 45s duplicate check doesn't drop them
    path = cfg.edited_dir / f"{streamer}-{_made[0]}.mp4"
    path.write_bytes(b"mp4")
    clip = Clip(streamer=streamer, status=ClipStatus.APPROVED, edited_path=str(path), title="t",
                created_at=utcnow() - timedelta(minutes=2 * _made[0]))
    db.insert_clip(cfg.db_path, clip)
    return clip


def test_routing(cfg, tmp_path):
    setup_channels(cfg, tmp_path)
    assert cfg.channel_for("allowed_streamer").name == "a"
    assert cfg.channel_for("streamer_b").name == "b"          # case-insensitive
    assert cfg.channel_for("streamer_c").name == "rest"       # catch-all


def test_no_catch_all_blocks_unrouted_streamer(cfg, tmp_path):
    setup_channels(cfg, tmp_path)
    cfg.youtube_channels.pop()  # remove "rest"
    clip = approved(cfg, "streamer_c")
    ok, why = safety.can_post(clip, cfg)
    assert not ok and "no YouTube channel" in why


def test_default_channel_from_env_when_none_configured(cfg):
    assert [c.name for c in cfg.channels()] == ["main"]
    assert cfg.channel_for("anyone").name == "main"


async def test_posts_go_to_right_channel_and_per_channel_cap(cfg, tmp_path):
    setup_channels(cfg, tmp_path)
    sent = []

    async def fake(clip, c):
        sent.append(c.channel_for(clip.streamer).name)
        return f"https://youtube.com/shorts/{clip.id}"

    first_a, second_a = approved(cfg, "allowed_streamer"), approved(cfg, "allowed_streamer")
    b = approved(cfg, "streamer_b")
    assert await publish(first_a.id, cfg, uploaders={"youtube": fake}) == ClipStatus.POSTED
    assert await publish(second_a.id, cfg, uploaders={"youtube": fake}) == ClipStatus.APPROVED  # "a" cap is 1
    assert await publish(b.id, cfg, uploaders={"youtube": fake}) == ClipStatus.POSTED          # "b" unaffected
    assert sent == ["a", "b"]
    assert "youtube:a" in db.get_clip(cfg.db_path, first_a.id).platform_urls
    assert safety.posts_today_on(cfg, cfg.channel("a")) == 1
    assert safety.posts_today_on(cfg, cfg.channel("rest")) == 0


def test_legacy_youtube_key_counts_for_first_channel(cfg):
    clip = Clip(streamer="allowed_streamer", status=ClipStatus.POSTED, posted_at=utcnow(),
                platform_urls={"youtube": "https://youtube.com/shorts/old"})
    db.insert_clip(cfg.db_path, clip)
    assert safety.posts_today_on(cfg, cfg.channels()[0]) == 1


def test_channel_not_logged_in_waits_instead_of_failing(cfg, tmp_path):
    setup_channels(cfg, tmp_path)
    (tmp_path / "b.json").unlink()
    clip = approved(cfg, "streamer_b")
    ok, why = safety.can_post(clip, cfg)
    assert not ok and "isn't logged in" in why
