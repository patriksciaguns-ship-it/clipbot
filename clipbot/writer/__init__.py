"""Writer stage: EDITED clip -> title, caption, hashtags, virality score -> WRITTEN / REJECTED / FAILED.

Flow:
  1. load the clip, check status + streamer permission
  2. ask Claude (or the canned offline replies) for strict JSON
  3. validate it; if invalid, tell Claude the exact errors and ask ONCE more
  4. if it will be kept, trim the video to the part Claude picked (cut_start..cut_end)
  5. decide: spoiler or low score -> REJECTED, else WRITTEN (fields are saved either way)
"""
from __future__ import annotations

import asyncio
import logging

import anthropic

from clipbot import db
from clipbot.config import Config
from clipbot.models import Clip, ClipStatus
from clipbot.writer import cut as cutter
from clipbot.writer import finish as finisher
from clipbot.writer import frames as frame_grabber
from clipbot.writer.canned import canned_reply
from clipbot.writer.parse import parse_reply
from clipbot.writer.prompt import SYSTEM_PROMPT, build_retry_message, build_user_content
from clipbot.writer.taste import taste_section

__all__ = ["write_clip"]

log = logging.getLogger(__name__)

# Thinking tokens count toward max_tokens, so leave room above the ~200-token JSON reply.
MAX_TOKENS = 2000
EFFORT = "low"                 # short, judgement-light task; keeps cost and latency down
RETRY_BACKOFF_SECONDS = 3.0    # wait before retrying a failed API call (tests set this to 0)

# Tests replace this with a function that returns a fake client.
_client_factory = anthropic.AsyncAnthropic
CLAUDE_TIMEOUT = 120.0   # seconds per call
_clients: dict = {}   # one reusable client per (factory, key): creating one per clip leaks connections


def _get_client(api_key: str):
    key = (_client_factory, api_key)  # holding the factory itself (not its id) keeps keys unique
    if key not in _clients:
        # A call normally takes 2-20s. Without a limit, a connection dropped by a sleeping Mac
        # hung for an hour before failing; now it gives up after 2 minutes and retries twice.
        _clients[key] = _client_factory(api_key=api_key, timeout=CLAUDE_TIMEOUT, max_retries=2)
    return _clients[key]


class WriterError(Exception):
    """Something went wrong talking to Claude (already logged with details)."""


async def write_clip(clip_id: str, cfg: Config, *, offline: bool = False) -> ClipStatus:
    clip = db.get_clip(cfg.db_path, clip_id)
    if clip is None:
        log.error("writer: clip %s not found", clip_id)
        return ClipStatus.FAILED
    if clip.status != ClipStatus.EDITED:
        # Don't touch the row: it belongs to another stage right now.
        log.error("writer: clip %s has status %s, expected edited", clip_id, clip.status.value)
        return ClipStatus.FAILED

    streamer = cfg.streamer(clip.streamer)
    if streamer is None or streamer.permission is not True:
        return _fail(cfg, clip_id, f"no permission for streamer {clip.streamer}")

    frames: list[tuple[float, str]] = []
    if offline:
        ask = _offline_asker(clip)
    else:
        if not cfg.secrets.anthropic_api_key:
            return _fail(cfg, clip_id, "ANTHROPIC_API_KEY is not set (add it to .env, or run with offline=True)")
        ask = _claude_asker(_get_client(cfg.secrets.anthropic_api_key), cfg.writer_model,
                            system_prompt(cfg))
        frames = await frame_grabber.extract_frames(clip.edited_path)

    try:
        result = await _get_valid_result(clip, ask, frames)
    except WriterError as e:
        return _fail(cfg, clip_id, str(e))

    # Trim everything worth a look: clips that pass, and near misses you may rescue from the dashboard.
    keep = not result["spoiler"] and result["virality_score"] >= min(cfg.thresholds.min_virality,
                                                                    cfg.thresholds.near_miss_min)
    if keep and clip.edited_path:
        if cfg.hook_title or cfg.punch_zoom:
            await finisher.finish(clip.edited_path, result["cut"], result["title"], result.get("moment"),
                                  hook=cfg.hook_title, zoom=cfg.punch_zoom)
        elif result["cut"]:
            await cutter.apply_cut(clip.edited_path, *result["cut"])
    return _decide_and_save(cfg, clip, result)


# ---------- getting a valid reply ----------

async def _get_valid_result(clip: Clip, ask, frames: list[tuple[float, str]] | None = None) -> dict:
    """`ask(messages) -> reply text`. Tries once, then retries once with the validation errors."""
    messages = [{"role": "user", "content": build_user_content(clip, frames or [])}]
    errors: list[str] = []
    for attempt in (1, 2):
        reply = await ask(messages)
        # Last try: a title a few characters too long is trimmed rather than losing the clip.
        result, errors = parse_reply(reply, clip.streamer, trim_title=attempt == 2)
        if result is not None:
            return result
        log.warning("writer: clip %s attempt %d invalid reply: %s", clip.id, attempt, "; ".join(errors))
        messages += [
            {"role": "assistant", "content": reply},
            {"role": "user", "content": build_retry_message(errors)},
        ]
    raise WriterError("invalid reply twice: " + "; ".join(errors))


def system_prompt(cfg: Config) -> str:
    """The scoring rules plus what the owner has posted and rejected so far."""
    taste = taste_section(cfg.db_path)
    return f"{SYSTEM_PROMPT}\n{taste}\n" if taste else SYSTEM_PROMPT


def _claude_asker(client, model: str, system: str = SYSTEM_PROMPT):
    async def ask(messages: list[dict]) -> str:
        response = await _create_with_retry(client, model, messages, system)
        if getattr(response, "stop_reason", None) == "refusal":
            raise WriterError("Claude declined to answer (stop_reason=refusal)")
        return "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
    return ask


async def _create_with_retry(client, model: str, messages: list[dict], system: str = SYSTEM_PROMPT):
    """One API call, retried once after a short pause if it errors."""
    for attempt in (1, 2):
        try:
            return await client.messages.create(
                model=model,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=messages,
                output_config={"effort": EFFORT},
            )
        except anthropic.APIError as e:
            log.warning("writer: Claude API error (attempt %d/2): %s", attempt, e)
            if attempt == 2:
                raise WriterError(f"Claude API failed twice: {e}") from e
            await asyncio.sleep(RETRY_BACKOFF_SECONDS)


def _offline_asker(clip: Clip):
    async def ask(messages: list[dict]) -> str:
        return canned_reply(clip)
    return ask


# ---------- decision ----------

def _decide_and_save(cfg: Config, clip: Clip, result: dict) -> ClipStatus:
    reason = result["reason"]
    score = result["virality_score"]
    min_score = cfg.thresholds.min_virality

    if result["spoiler"]:
        status = ClipStatus.REJECTED
        reason = f"spoiler: {reason}"
    elif score < min_score:
        status = ClipStatus.REJECTED
    else:
        status = ClipStatus.WRITTEN

    db.update_status(
        cfg.db_path, clip.id, status,
        title=result["title"],
        caption=result["caption"],
        hashtags=result["hashtags"],
        virality_score=score,
        reason=reason,
    )
    log.info("writer: clip %s score=%.1f (min %.1f) spoiler=%s cut=%s -> %s | %s | reason: %s",
             clip.id, score, min_score, result["spoiler"], result["cut"], status.value, result["title"], reason)
    return status


def _fail(cfg: Config, clip_id: str, why: str) -> ClipStatus:
    log.error("writer: clip %s failed: %s", clip_id, why)
    db.update_status(cfg.db_path, clip_id, ClipStatus.FAILED, reason=f"writer: {why}")
    return ClipStatus.FAILED
