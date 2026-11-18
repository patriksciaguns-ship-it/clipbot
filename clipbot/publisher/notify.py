"""Optional Telegram ping when a clip lands in the review queue. Never fatal."""
from __future__ import annotations

import logging
import os

import httpx

from clipbot.config import Config
from clipbot.models import Clip

log = logging.getLogger(__name__)

# Where the dashboard lives, shown in the ping. Not a secret, so a plain env var is fine.
DASHBOARD_URL = os.environ.get("CLIPBOT_DASHBOARD_URL", "http://localhost:8000")


def _make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10)


def review_message(clip: Clip) -> str:
    score = f"{clip.virality_score:.1f}" if clip.virality_score is not None else "?"
    return (
        f"New clip to review\n"
        f"{clip.title or '(no title)'}\n"
        f"Score: {score}/10 · Streamer: {clip.streamer}\n"
        f"Review it: {DASHBOARD_URL}"
    )


async def send_telegram(text: str, cfg: Config) -> bool:
    """Send a message if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are both set. Returns True if sent."""
    token, chat_id = cfg.secrets.telegram_bot_token, cfg.secrets.telegram_chat_id
    if not token or not chat_id:
        return False
    try:
        async with _make_client() as client:
            r = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data={"chat_id": chat_id, "text": text},
            )
            r.raise_for_status()
        return True
    except httpx.HTTPError as e:
        # Don't log the URL: it contains the bot token.
        log.warning("telegram ping failed: %s", type(e).__name__)
        return False
