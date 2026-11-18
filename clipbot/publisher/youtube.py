"""YouTube Shorts upload via the YouTube Data API v3.

One-time setup (opens a browser, saves the token so the server never has to):
    ./venv/bin/python -m clipbot.publisher.youtube --auth

`upload(clip, cfg)` then uses the cached token, refreshing it when it expires.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from clipbot.config import Config, load_config
from clipbot.models import Clip
from clipbot.publisher.errors import PermanentUploadError

log = logging.getLogger(__name__)

# Change to "private" or "unlisted" if you want to check uploads on YouTube before they go live.
DEFAULT_PRIVACY = "public"

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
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

def load_credentials(cfg: Config):
    """Load the cached token, refreshing it if needed. Never opens a browser."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token_file = Path(cfg.secrets.youtube_token_file)
    if not token_file.exists():
        raise PermanentUploadError(
            f"no YouTube token at {token_file}; run: python -m clipbot.publisher.youtube --auth"
        )
    creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if creds.expired and creds.refresh_token:
        log.info("refreshing YouTube token")
        creds.refresh(Request())
        token_file.write_text(creds.to_json())
    if not creds.valid:
        raise PermanentUploadError("YouTube token invalid; run: python -m clipbot.publisher.youtube --auth")
    return creds


def run_auth_flow(cfg: Config) -> None:
    """One-time browser login. Saves the token to cfg.secrets.youtube_token_file."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    secrets_file = Path(cfg.secrets.youtube_client_secrets_file)
    if not secrets_file.exists():
        raise SystemExit(f"client secrets file not found: {secrets_file} (download it from Google Cloud Console)")
    flow = InstalledAppFlow.from_client_secrets_file(str(secrets_file), SCOPES)
    creds = flow.run_local_server(port=0)
    Path(cfg.secrets.youtube_token_file).write_text(creds.to_json())
    print(f"Saved YouTube token to {cfg.secrets.youtube_token_file}")


# ---------- upload ----------

def _upload_sync(path: str, body: dict, cfg: Config) -> str:
    """Blocking resumable upload. Returns the YouTube video id."""
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    creds = load_credentials(cfg)
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    media = MediaFileUpload(path, mimetype="video/mp4", chunksize=CHUNK_SIZE, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    try:
        response = None
        while response is None:
            status, response = request.next_chunk()
            if status:
                log.info("YouTube upload %d%%", int(status.progress() * 100))
    except HttpError as e:
        if e.resp.status in TRANSIENT_HTTP_CODES:
            raise  # publisher retries these
        raise PermanentUploadError(f"YouTube HTTP {e.resp.status}: {e}") from e
    return response["id"]


async def upload(clip: Clip, cfg: Config) -> str:
    """Upload the clip's edited video. Returns the public Shorts URL."""
    video_id = await asyncio.to_thread(_upload_sync, clip.edited_path, build_body(clip), cfg)
    return f"https://youtube.com/shorts/{video_id}"


def main() -> None:
    parser = argparse.ArgumentParser(description="YouTube helper for ClipBot")
    parser.add_argument("--auth", action="store_true", help="run the one-time browser login")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()
    if not args.auth:
        parser.print_help()
        return
    run_auth_flow(load_config(args.config))


if __name__ == "__main__":
    main()
