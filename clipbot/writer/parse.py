"""Turn Claude's text reply into a checked dict. Pure functions, no I/O."""
from __future__ import annotations

import json

MAX_TITLE_LEN = 60
MIN_HASHTAGS = 3
MAX_HASHTAGS = 5


def extract_json(text: str) -> dict:
    """Return the first {...} object in `text`. Tolerates ```json fences and leading chatter.
    Raises ValueError if there is no JSON object."""
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text, start)
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        if isinstance(obj, dict):
            return obj
        start = text.find("{", start + 1)
    raise ValueError("reply did not contain a JSON object")


def validate(data: dict, streamer: str) -> list[str]:
    """Return a list of human-readable problems. Empty list = valid."""
    errors: list[str] = []

    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        errors.append("title must be a non-empty string")
    elif len(title.strip()) > MAX_TITLE_LEN:
        errors.append(f"title is {len(title.strip())} characters, max is {MAX_TITLE_LEN}")

    caption = data.get("caption")
    if not isinstance(caption, str) or not caption.strip():
        errors.append("caption must be a non-empty string")
    elif streamer.lower() not in caption.lower():
        errors.append(f'caption must credit the streamer, e.g. "🎥 twitch.tv/{streamer}"')

    tags = data.get("hashtags")
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        errors.append("hashtags must be a list of strings")
    else:
        if not MIN_HASHTAGS <= len(tags) <= MAX_HASHTAGS:
            errors.append(f"hashtags must have {MIN_HASHTAGS}-{MAX_HASHTAGS} items, got {len(tags)}")
        bad = [t for t in tags if not t.startswith("#") or " " in t.strip() or len(t.strip()) < 2]
        if bad:
            errors.append(f'every hashtag must start with "#" and have no spaces, bad: {bad}')

    score = data.get("virality_score")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        errors.append("virality_score must be a number")
    elif not 1 <= score <= 10:
        errors.append(f"virality_score must be between 1 and 10, got {score}")

    reason = data.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        errors.append("reason must be a non-empty string")

    if not isinstance(data.get("spoiler"), bool):
        errors.append("spoiler must be true or false")

    if "cut_start" in data or "cut_end" in data:
        cs, ce = data.get("cut_start"), data.get("cut_end")
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (cs, ce)):
            errors.append("cut_start and cut_end must both be numbers (seconds)")
        elif not 0 <= cs < ce:
            errors.append(f"cut_start must be >= 0 and before cut_end, got {cs} and {ce}")

    return errors


def shorten_title(title: str, limit: int = MAX_TITLE_LEN) -> str:
    """Cut a title to `limit` characters at a word break, dropping dangling punctuation."""
    title = " ".join(title.split())
    if len(title) <= limit:
        return title
    cut = title[:limit + 1].rsplit(" ", 1)[0] if " " in title[:limit + 1] else title[:limit]
    return cut[:limit].rstrip(" ,;:-–—&|/")


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def parse_reply(text: str, streamer: str, *, trim_title: bool = False) -> tuple[dict | None, list[str]]:
    """Extract + validate. Returns (clean_data, []) on success or (None, errors) on failure.
    trim_title=True shortens an over-long title instead of rejecting it (used on the last attempt)."""
    try:
        data = extract_json(text)
    except ValueError as e:
        return None, [str(e)]
    if trim_title and isinstance(data.get("title"), str):
        data["title"] = shorten_title(data["title"])
    errors = validate(data, streamer)
    if errors:
        return None, errors
    clean = {
        "title": data["title"].strip(),
        "caption": data["caption"].strip(),
        "hashtags": [t.strip() for t in data["hashtags"]],
        "virality_score": float(data["virality_score"]),
        "reason": " ".join(data["reason"].split()),  # force one line
        "spoiler": data["spoiler"],
        "cut": (float(data["cut_start"]), float(data["cut_end"])) if "cut_start" in data else None,
        "moment": _number(data.get("moment_at")),
    }
    return clean, []
