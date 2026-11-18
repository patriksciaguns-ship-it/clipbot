"""YouTube Shorts upload via the YouTube Data API v3.

One-time setup per channel (opens a browser, saves the token so the server never has to):
    ./venv/bin/python -m clipbot.publisher.youtube --auth --channel main
    ./venv/bin/python -m clipbot.publisher.youtube --list      # channels + which are logged in

`upload(clip, cfg)` sends the clip to the channel that owns its streamer (config.yaml
`youtube_channels`), using that channel's cached token and refreshing it when it expires.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from clipbot.config import Config, YouTubeChannel, load_config
from clipbot.models import Clip
from clipbot.publisher.errors import PermanentUploadError

log = logging.getLogger(__name__)

# Change to "private" or "unlisted" if you want to check uploads on YouTube before they go live.
DEFAULT_PRIVACY = "public"

UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
READ_SCOPE = "https://www.googleapis.com/auth/youtube.readonly"   # only to show which channel you logged into
SCOPES = [UPLOAD_SCOPE, READ_SCOPE]
CATEGORY_GAMING = "20"
TITLE_LIMIT = 100           # YouTube's hard limit
CHUNK_SIZE = 8 * 1024 * 1024
TRANSIENT_HTTP_CODES = {429, 500, 502, 503, 504}


# ---------- metadata ----------

def build_title(clip: Clip) -> str:
    # YouTube rejects titles containing < or >.
    title = (clip.title or f"{clip.streamer} clip").replace("<", "").replace(">", "").strip()
    title = title[:TITLE_LIMIT]
    if "#shorts" not in title.lower() and len(title) + len(" #Shorts") <= TITLE_LIMIT:
        title += " #Shorts"
    return title


def hashtags(clip: Clip) -> list[str]:
    return ["#" + h.lstrip("#").strip() for h in clip.hashtags if h.strip("# ")]


def build_body(clip: Clip) -> dict:
    description = "\n\n".join(part for part in [clip.caption or "", " ".join(hashtags(clip))] if part)
    return {
        "snippet": {
            "title": build_title(clip),
            "description": description.replace("<", "").replace(">", ""),
            "tags": [h.lstrip("#") for h in hashtags(clip)],
            "categoryId": CATEGORY_GAMING,
        },
        "status": {"privacyStatus": DEFAULT_PRIVACY, "selfDeclaredMadeForKids": False},
    }


# ---------- auth ----------

def load_credentials(channel: YouTubeChannel):
    """Load the channel's cached token, refreshing it if needed. Never opens a browser."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token_file = Path(channel.token_file)
    login_cmd = f"python -m clipbot.publisher.youtube --auth --channel {channel.name}"
    if not token_file.exists():
        raise PermanentUploadError(f"channel '{channel.name}' isn't logged in ({token_file} missing); run: {login_cmd}")
    creds = Credentials.from_authorized_user_file(str(token_file))  # keep whatever scopes it was granted
    if creds.expired and creds.refresh_token:
        log.info("refreshing YouTube token for channel %s", channel.name)
        creds.refresh(Request())
        token_file.write_text(creds.to_json())
    if not creds.valid:
        raise PermanentUploadError(f"YouTube token for '{channel.name}' is invalid; run: {login_cmd}")
    return creds


def channel_title(creds) -> str | None:
    """Name of the YouTube channel these credentials belong to (None if the token can't read it)."""
    from googleapiclient.discovery import build

    if READ_SCOPE not in (creds.scopes or []):
        return None
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    items = youtube.channels().list(part="snippet", mine=True).execute().get("items", [])
    return items[0]["snippet"]["title"] if items else None


def run_auth_flow(channel: YouTubeChannel) -> None:
    """One-time browser login for one channel. Saves the token to channel.token_file."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    secrets_file = Path(channel.client_secrets_file)
    if not secrets_file.exists():
        raise SystemExit(f"client secrets file not found: {secrets_file} (download it from Google Cloud Console)")
    print(f"Logging in channel '{channel.name}'. In the browser, pick the Google account AND the "
          f"YouTube channel you want '{channel.name}' to post to.")
    flow = InstalledAppFlow.from_client_secrets_file(str(secrets_file), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent select_account")
    Path(channel.token_file).write_text(creds.to_json())
    Path(channel.token_file).chmod(0o600)
    title = channel_title(creds)
    print(f"Saved token to {channel.token_file}")
    print(f"'{channel.name}' will post to YouTube channel: {title or '(no channel found on this account!)'}")


# ---------- upload ----------

def _upload_sync(path: str, body: dict, channel: YouTubeChannel) -> str:
    """Blocking resumable upload. Returns the YouTube video id."""
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    creds = load_credentials(channel)
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    media = MediaFileUpload(path, mimetype="video/mp4", chunksize=CHUNK_SIZE, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    try:
        response = None
        while response is None:
            status, response = request.next_chunk()
            if status:
                log.info("YouTube upload to %s: %d%%", channel.name, int(status.progress() * 100))
    except HttpError as e:
        if e.resp.status in TRANSIENT_HTTP_CODES:
            raise  # publisher retries these
        raise PermanentUploadError(f"YouTube HTTP {e.resp.status}: {e}") from e
    return response["id"]


async def upload(clip: Clip, cfg: Config) -> str:
    """Upload the clip's edited video to its streamer's channel. Returns the Shorts URL."""
    channel = cfg.channel_for(clip.streamer)
    if channel is None:
        raise PermanentUploadError(f"no YouTube channel set up for '{clip.streamer}'")
    log.info("uploading clip %s (%s) to channel '%s'", clip.id, clip.streamer, channel.name)
    video_id = await asyncio.to_thread(_upload_sync, clip.edited_path, build_body(clip), channel)
    return f"https://youtube.com/shorts/{video_id}"


def list_channels(cfg: Config) -> None:
    for ch in cfg.channels():
        logged_in = "logged in" if Path(ch.token_file).exists() else "NOT logged in"
        who = ", ".join(ch.streamers) if ch.streamers else "everyone not listed elsewhere"
        print(f"{ch.name:<16} {logged_in:<14} cap {ch.daily_cap}/day  project {ch.client_secrets_file}  <- {who}")


def main() -> None:
    parser = argparse.ArgumentParser(description="YouTube helper for ClipBot")
    parser.add_argument("--auth", action="store_true", help="run the one-time browser login for a channel")
    parser.add_argument("--channel", help="channel name from config.yaml youtube_channels (default: the first)")
    parser.add_argument("--list", action="store_true", help="show channels and which are logged in")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()
    cfg = load_config(args.config)
    if args.list:
        list_channels(cfg)
        return
    if not args.auth:
        parser.print_help()
        return
    channel = cfg.channel(args.channel) if args.channel else cfg.channels()[0]
    if channel is None:
        raise SystemExit(f"no channel named '{args.channel}' in config.yaml; have: "
                         f"{[c.name for c in cfg.channels()]}")
    run_auth_flow(channel)


if __name__ == "__main__":
    main()
