"""Writer tests. A fake Claude client is injected; nothing ever touches the network."""
import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest

import clipbot.writer as writer
from clipbot import db
from clipbot.models import Clip, ClipStatus
from clipbot.writer.parse import extract_json, parse_reply
from clipbot.writer.prompt import SYSTEM_PROMPT, build_user_message

STREAMER = "allowed_streamer"


def reply(**overrides) -> str:
    data = {
        "title": "He did NOT expect that",
        "caption": f"Absolute chaos 🎥 twitch.tv/{STREAMER} #GTA6 #Twitch #Gaming",
        "hashtags": ["#GTA6", "#Twitch", "#Gaming"],
        "virality_score": 8,
        "reason": "Instant payoff and chat exploded.",
        "spoiler": False,
    }
    data.update(overrides)
    return json.dumps(data)


class FakeClient:
    """Mimics anthropic.AsyncAnthropic: `.messages.create(...)` returns the next scripted item.
    An item that is an Exception gets raised instead."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []
        self.messages = self

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=item)])


@pytest.fixture
def make_clip(cfg):
    def _make(transcript="NO WAY he just jumped the bridge", status=ClipStatus.EDITED, streamer=STREAMER):
        clip = Clip(streamer=streamer, transcript=transcript, status=status,
                    chat_sample=["KEKW", "CLIP IT", "no way LUL"])
        db.insert_clip(cfg.db_path, clip)
        return clip.id
    return _make


@pytest.fixture
def fake(cfg, monkeypatch):
    """Call fake(*replies) to install a FakeClient and give the config an API key."""
    cfg.secrets.anthropic_api_key = "test-key"
    monkeypatch.setattr(writer, "RETRY_BACKOFF_SECONDS", 0)

    def _install(*script):
        client = FakeClient(*script)
        monkeypatch.setattr(writer, "_client_factory", lambda **kw: client)
        return client
    return _install


async def test_good_json_is_written_and_saved(cfg, make_clip, fake):
    client = fake(reply())
    clip_id = make_clip()
    assert await writer.write_clip(clip_id, cfg) == ClipStatus.WRITTEN
    saved = db.get_clip(cfg.db_path, clip_id)
    assert saved.status == ClipStatus.WRITTEN
    assert saved.title == "He did NOT expect that"
    assert STREAMER in saved.caption
    assert saved.hashtags == ["#GTA6", "#Twitch", "#Gaming"]
    assert saved.virality_score == 8
    assert saved.reason == "Instant payoff and chat exploded."
    assert len(client.calls) == 1
    assert client.calls[0]["model"] == cfg.writer_model


async def test_fenced_json_accepted(cfg, make_clip, fake):
    client = fake("Sure! Here you go:\n```json\n" + reply() + "\n```")
    assert await writer.write_clip(make_clip(), cfg) == ClipStatus.WRITTEN
    assert len(client.calls) == 1


async def test_bad_then_good_retries_once(cfg, make_clip, fake):
    client = fake("I think this clip is great!", reply())
    assert await writer.write_clip(make_clip(), cfg) == ClipStatus.WRITTEN
    assert len(client.calls) == 2
    followup = client.calls[1]["messages"][-1]["content"]
    assert "not valid" in followup


async def test_bad_twice_fails(cfg, make_clip, fake):
    client = fake("nope", reply(virality_score=42))
    clip_id = make_clip()
    assert await writer.write_clip(clip_id, cfg) == ClipStatus.FAILED
    assert len(client.calls) == 2
    saved = db.get_clip(cfg.db_path, clip_id)
    assert saved.status == ClipStatus.FAILED
    assert "virality_score" in saved.reason


async def test_low_score_rejected_but_fields_saved(cfg, make_clip, fake):
    fake(reply(virality_score=3, reason="Slow and quiet."))
    clip_id = make_clip()
    assert await writer.write_clip(clip_id, cfg) == ClipStatus.REJECTED
    saved = db.get_clip(cfg.db_path, clip_id)
    assert saved.virality_score == 3
    assert saved.title and saved.caption and saved.hashtags


async def test_spoiler_rejected_with_prefix(cfg, make_clip, fake):
    fake(reply(spoiler=True, virality_score=9, reason="Full ending cutscene."))
    clip_id = make_clip()
    assert await writer.write_clip(clip_id, cfg) == ClipStatus.REJECTED
    assert db.get_clip(cfg.db_path, clip_id).reason == "spoiler: Full ending cutscene."


async def test_title_too_long_triggers_retry(cfg, make_clip, fake):
    client = fake(reply(title="x" * 61), reply())
    assert await writer.write_clip(make_clip(), cfg) == ClipStatus.WRITTEN
    assert len(client.calls) == 2
    assert "title is 61 characters" in client.calls[1]["messages"][-1]["content"]


async def test_title_still_too_long_on_retry_is_trimmed(cfg, make_clip, fake):
    long_title = "He thought nobody was watching and then the whole chat saw it happen"
    client = fake(reply(title=long_title), reply(title=long_title))
    clip_id = make_clip()
    assert await writer.write_clip(clip_id, cfg) == ClipStatus.WRITTEN
    assert len(client.calls) == 2
    title = db.get_clip(cfg.db_path, clip_id).title
    assert len(title) <= 60 and long_title.startswith(title) and not title.endswith(" ")


def test_shorten_title_cuts_at_word_break():
    from clipbot.writer.parse import shorten_title
    assert shorten_title("short one") == "short one"
    assert shorten_title("word " * 20) == ("word " * 12).strip()
    assert shorten_title("x" * 70) == "x" * 60
    assert shorten_title("a" * 55 + " -- tail end") == "a" * 55


async def test_missing_api_key_fails_without_client(cfg, make_clip, monkeypatch):
    def boom(**kw):
        raise AssertionError("client must not be created")
    monkeypatch.setattr(writer, "_client_factory", boom)
    cfg.secrets.anthropic_api_key = ""
    clip_id = make_clip()
    assert await writer.write_clip(clip_id, cfg) == ClipStatus.FAILED
    assert "ANTHROPIC_API_KEY" in db.get_clip(cfg.db_path, clip_id).reason


async def test_api_error_twice_fails(cfg, make_clip, fake):
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))
    client = fake(err, err)
    assert await writer.write_clip(make_clip(), cfg) == ClipStatus.FAILED
    assert len(client.calls) == 2


async def test_api_error_once_then_ok(cfg, make_clip, fake):
    err = anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))
    client = fake(err, reply())
    assert await writer.write_clip(make_clip(), cfg) == ClipStatus.WRITTEN
    assert len(client.calls) == 2


async def test_offline_hype_written_without_client(cfg, make_clip, monkeypatch):
    def boom(**kw):
        raise AssertionError("client must not be created offline")
    monkeypatch.setattr(writer, "_client_factory", boom)
    clip_id = make_clip()
    assert await writer.write_clip(clip_id, cfg, offline=True) == ClipStatus.WRITTEN
    saved = db.get_clip(cfg.db_path, clip_id)
    assert f"twitch.tv/{STREAMER}" in saved.caption
    assert saved.virality_score >= cfg.thresholds.min_virality


async def test_offline_spoiler_rejected(cfg, make_clip):
    clip_id = make_clip(transcript="wait is this the ending cutscene?")
    assert await writer.write_clip(clip_id, cfg, offline=True) == ClipStatus.REJECTED
    assert db.get_clip(cfg.db_path, clip_id).reason.startswith("spoiler: ")


async def test_offline_history_is_not_a_spoiler(cfg, make_clip):
    clip_id = make_clip(transcript="worst jump in history")
    assert await writer.write_clip(clip_id, cfg, offline=True) == ClipStatus.WRITTEN


async def test_wrong_status_fails_and_leaves_row_alone(cfg, make_clip, fake):
    fake(reply())
    clip_id = make_clip(status=ClipStatus.DOWNLOADED)
    assert await writer.write_clip(clip_id, cfg) == ClipStatus.FAILED
    assert db.get_clip(cfg.db_path, clip_id).status == ClipStatus.DOWNLOADED


async def test_missing_clip_fails(cfg):
    assert await writer.write_clip("doesnotexist", cfg, offline=True) == ClipStatus.FAILED


async def test_streamer_without_permission_fails(cfg, make_clip):
    clip_id = make_clip(streamer="no_permission")
    assert await writer.write_clip(clip_id, cfg, offline=True) == ClipStatus.FAILED


def test_prompt_has_rubric_and_chat_sample():
    for word in ["first 3 seconds", "no context", "audio reaction", "chat reaction",
                 "Slow", "dead air", "spoiler", "cutscene", "Rockstar", "GTA 6", "JSON only"]:
        assert word.lower() in SYSTEM_PROMPT.lower(), word
    clip = Clip(streamer="x", transcript="hello", chat_sample=["KEKW", "CLIP IT"])
    msg = build_user_message(clip)
    assert "KEKW" in msg and "CLIP IT" in msg and "hello" in msg


def test_extract_json_handles_braces_in_text():
    assert extract_json('blah {not json} then {"a": "b}"} trailing')["a"] == "b}"


def test_parse_reply_rejects_bad_hashtags_and_missing_credit():
    _, errors = parse_reply(reply(hashtags=["GTA6", "#a", "#b"], caption="no credit"), STREAMER)
    assert any("hashtag" in e for e in errors)
    assert any("credit" in e for e in errors)
