"""Loads config.yaml (behaviour) + .env (secrets) into one typed Config object."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv


@dataclass
class Crop:
    x: int
    y: int
    w: int
    h: int


@dataclass
class StreamerConfig:
    twitch_login: str
    permission: bool = False          # never clip/post a streamer without explicit permission
    facecam: Crop | None = None       # crop rect in the SOURCE video (pixels); None = blurred-bg layout
    min_viewers: int = 0
    record: bool = False              # record the stream ourselves (for channels that block Twitch clipping)


@dataclass
class Thresholds:
    spike_zscore: float = 3.0         # msgs/10s must be this many std-devs above the 5-min baseline
    cooldown_seconds: int = 120       # per channel, after a trigger
    min_virality: float = 6.0         # writer auto-rejects below this
    near_miss_min: float = 6.0        # min_virality > score >= this: rejected, but trimmed and kept
                                      # on the dashboard's Near misses tab so you can rescue it
    window_seconds: int = 10
    baseline_seconds: int = 300
    min_unique_chatters: int = 8      # in the spike window (stops one spammer triggering)
    min_hype_ratio: float = 0.3       # share of window messages that contain a hype signal


@dataclass
class Secrets:
    twitch_client_id: str = ""
    twitch_client_secret: str = ""
    twitch_user_token: str = ""       # needs clips:edit scope
    twitch_refresh_token: str = ""
    anthropic_api_key: str = ""
    youtube_client_secrets_file: str = "client_secret.json"
    youtube_token_file: str = "youtube_token.json"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""


@dataclass
class YouTubeChannel:
    name: str                                   # your own short label, e.g. "main", "gta-clips-2"
    client_secrets_file: str = "client_secret.json"   # OAuth client from a Google Cloud project
    token_file: str = "youtube_token.json"      # written by `python -m clipbot.publisher.youtube --auth --channel NAME`
    daily_cap: int = 5
    streamers: list[str] = field(default_factory=list)  # Twitch logins routed here; empty = catch-all
    title: str = ""                             # name shown on the review page tabs, e.g. "Chat Went Crazy"

    @property
    def label(self) -> str:
        return self.title or self.name

    @property
    def is_catch_all(self) -> bool:
        return not self.streamers


@dataclass
class Config:
    streamers: list[StreamerConfig] = field(default_factory=list)
    thresholds: Thresholds = field(default_factory=Thresholds)
    youtube_channels: list[YouTubeChannel] = field(default_factory=list)
    daily_post_cap: int = 5                     # total posts per day across ALL channels (safety net)
    auto_post: bool = False
    kill_switch_path: str = "KILL"
    db_path: str = "clipbot.db"
    clips_dir: str = "clips"
    writer_model: str = "claude-sonnet-5-5"
    enable_youtube: bool = True
    hook_title: bool = True                     # show the title big for the first ~3s of each clip
    keep_awake: bool = True                     # stop the Mac sleeping while ClipBot runs
    punch_zoom: bool = True                     # quick zoom-in on the moment Claude marks as the payoff
    enable_tiktok: bool = False
    enable_instagram: bool = False
    secrets: Secrets = field(default_factory=Secrets)

    @property
    def raw_dir(self) -> Path:
        return Path(self.clips_dir) / "raw"

    @property
    def edited_dir(self) -> Path:
        return Path(self.clips_dir) / "edited"

    def streamer(self, login: str) -> StreamerConfig | None:
        login = login.lower()
        return next((s for s in self.streamers if s.twitch_login.lower() == login), None)

    def kill_switch_on(self) -> bool:
        return Path(self.kill_switch_path).exists()

    def channels(self) -> list[YouTubeChannel]:
        """Configured channels, or one 'main' channel built from .env if none are listed."""
        if self.youtube_channels:
            return self.youtube_channels
        return [YouTubeChannel("main", self.secrets.youtube_client_secrets_file,
                               self.secrets.youtube_token_file, daily_cap=self.daily_post_cap)]

    def channel(self, name: str) -> YouTubeChannel | None:
        return next((c for c in self.channels() if c.name == name), None)

    def channel_for(self, streamer_login: str) -> YouTubeChannel | None:
        """The channel that owns this streamer, else the first catch-all channel, else None."""
        login = streamer_login.lower()
        chans = self.channels()
        owner = next((c for c in chans if login in (s.lower() for s in c.streamers)), None)
        return owner or next((c for c in chans if c.is_catch_all), None)


def load_config(path: str | Path = "config.yaml", env_file: str | Path | None = ".env") -> Config:
    if env_file and Path(env_file).exists():
        load_dotenv(env_file)
    raw = yaml.safe_load(Path(path).read_text()) or {}

    streamers = []
    for s in raw.pop("streamers", []) or []:
        crop = s.pop("facecam", None)
        streamers.append(StreamerConfig(**s, facecam=Crop(**crop) if crop else None))

    thresholds = Thresholds(**(raw.pop("thresholds", {}) or {}))
    channels = [YouTubeChannel(**c) for c in raw.pop("youtube_channels", []) or []]
    names = [c.name for c in channels]
    if len(names) != len(set(names)):
        raise ValueError(f"youtube_channels names must be unique, got {names}")
    secrets = Secrets(**{
        name: os.environ.get(name.upper(), default.default)
        for name, default in Secrets.__dataclass_fields__.items()
    })
    return Config(streamers=streamers, thresholds=thresholds, youtube_channels=channels,
                  secrets=secrets, **raw)
