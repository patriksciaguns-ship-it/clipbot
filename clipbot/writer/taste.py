"""Teach the writer the owner's taste from their real dashboard decisions.

Every Approve / Reject on the dashboard is logged in the feedback table. Before scoring a clip,
Claude gets the newest of those decisions (what it scored each clip, the title, and whether the
owner posted it), so its 7+ comes to mean "the owner would post this", not just "looks exciting".
Updates itself: each new decision is used from the next clip on.
"""
from __future__ import annotations

import logging

from clipbot import db
from clipbot.models import Clip

log = logging.getLogger(__name__)

EXAMPLES_EACH = 12       # newest approved + newest rejected clips shown to Claude
MIN_EXAMPLES = 4         # fewer decisions than this in total: not enough to learn from yet
REASON_CHARS = 140


def _line(clip: Clip, note: str | None) -> str:
    score = f"{clip.virality_score:g}" if clip.virality_score is not None else "?"
    reason = " ".join((clip.reason or "").split())
    if len(reason) > REASON_CHARS:
        reason = reason[:REASON_CHARS].rsplit(" ", 1)[0] + "..."
    line = f'- [{clip.streamer}, you scored {score}] "{clip.title}" (your reason: {reason})'
    if note:
        line += f' Owner\'s note: "{" ".join(note.split())[:200]}"'
    return line


def taste_section(db_path: str) -> str:
    """The extra system-prompt section, or "" when there aren't enough decisions yet."""
    try:
        posted = db.get_decisions(db_path, "approved", EXAMPLES_EACH)
        rejected = db.get_decisions(db_path, "rejected", EXAMPLES_EACH)
    except Exception:
        log.exception("taste: could not read past decisions, scoring without them")
        return ""
    if len(posted) + len(rejected) < MIN_EXAMPLES:
        return ""
    parts = [
        "## The owner's taste (learn from their real decisions)",
        "The owner watches every clip you score 7 or more and decides whether to post it. Below are",
        "their newest decisions on clips you scored before. Score new clips the way THEY would decide:",
        "a clip like the ones they posted deserves 7+, a clip like the ones they rejected should score",
        "under 7 even if it sounded exciting. Look for the pattern (kind of moment, how clear the payoff",
        "is, how fast it lands) rather than copying titles. Never mention these examples in your reply.",
    ]
    if posted:
        parts += ["", "They POSTED these:"] + [_line(c, n) for c, n in posted]
    if rejected:
        parts += ["", "They REJECTED these:"] + [_line(c, n) for c, n in rejected]
    return "\n".join(parts)
