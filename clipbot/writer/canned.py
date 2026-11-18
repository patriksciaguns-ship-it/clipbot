"""Offline mode: fake-but-plausible Claude replies, picked deterministically from the clip.
They go through the exact same validation + decision code as real replies."""
from __future__ import annotations

import json
import re
import zlib

from clipbot.models import Clip

SPOILER_WORDS = ("cutscene", "ending", "story", "final mission", "spoiler")

HYPE_TITLES = [
    "He did NOT expect that to work",
    "Chat lost it after this",
    "The worst timing in GTA history",
    "Nobody saw this coming",
]


def _pick(options: list[str], seed_text: str) -> str:
    # crc32 instead of hash(): same input -> same output on every run.
    return options[zlib.crc32(seed_text.encode()) % len(options)]


def canned_reply(clip: Clip) -> str:
    """Return a JSON string shaped exactly like a real Claude reply."""
    transcript = (clip.transcript or "").lower()
    credit = f"🎥 twitch.tv/{clip.streamer}"

    if any(re.search(rf"\b{word}\b", transcript) for word in SPOILER_WORDS):
        data = {
            "title": "Story moment (not posting this one)",
            "caption": f"Story cutscene reaction. {credit} #GTA6 #Gaming #Twitch",
            "hashtags": ["#GTA6", "#Gaming", "#Twitch"],
            "virality_score": 5,
            "reason": "Mostly a story cutscene; spoiler risk and Rockstar takedowns.",
            "spoiler": True,
        }
    else:
        seed = transcript + "|" + "|".join(clip.chat_sample)
        data = {
            "title": _pick(HYPE_TITLES, seed),
            "caption": f"Instant chaos, chat went wild. {credit} #GTA6 #Twitch #Gaming #Funny",
            "hashtags": ["#GTA6", "#Twitch", "#Gaming", "#Funny"],
            "virality_score": 8,
            "reason": "Payoff in the first seconds with a loud streamer and chat reaction.",
            "spoiler": False,
        }
    return json.dumps(data, ensure_ascii=False)
