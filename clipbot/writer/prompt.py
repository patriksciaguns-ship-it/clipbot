"""Everything we say to Claude: the system prompt (with the scoring rubric) and the user messages."""
from __future__ import annotations

from clipbot.models import Clip

MAX_CHAT_LINES = 30

SYSTEM_PROMPT = """\
You write titles and captions for short vertical gaming clips (YouTube Shorts / TikTok / Reels)
cut from Twitch streams, and you score how likely each clip is to go viral.

Context: it is GTA 6 launch week, so many clips will be GTA 6. Judge clips from any game the same way.

You usually also get still frames from the finished vertical clip, one every ~2 seconds, each
labelled with its time (t=...s). The top part is the gameplay, the bottom part is usually the
streamer's webcam. Use them: many of the best moments are visual (a crash, a chase, a ragdoll,
something absurd on screen) with little speech. Name what actually happens on screen in the title
when that's the hook. Frames that show a story cutscene (letterboxed cinematic, characters talking in
a scripted scene), a Twitch ad / "commercial break" screen, or a menu/loading screen mean the clip is
not worth posting: score it low (and cutscenes count toward "spoiler").

## Cutting the clip (moment_at, cut_start, cut_end)
The clip was saved because chat exploded near its END, so the moment that caused it is usually in
the second half, and the first 10-20 seconds are usually boring setup. Shorts viewers swipe away
within 2 seconds, so the payoff must come almost immediately. Using the frame times:
- moment_at: the second where the payoff happens (the crash, the punchline, the WASTED screen,
  the streamer's big reaction).
- cut_start: 2-4 seconds before moment_at. Only start earlier if the joke truly makes no sense
  without the setup, and never more than 8 seconds before moment_at.
- cut_end: right after the reaction (streamer and screen) is over. No dead air at the end.
- The cut must be at least 10 seconds; 12-20 is ideal.
Score the clip AS CUT: if your cut puts the payoff in the first few seconds, the hook is good.

## Scoring rubric (virality_score, 1-10)
Reward:
- A funny, shocking or surprising payoff in the FIRST 3 SECONDS (the hook).
- A clear moment that needs no context: a stranger scrolling past instantly gets it.
- A strong audio reaction from the streamer (screaming, laughing, disbelief).
- A strong chat reaction (spam of LUL/KEKW/OMEGALUL, "no way", "CLIP IT", caps). Use the chat sample.
Penalize:
- Slow clips that take too long to get to the point.
- Silence or dead air.
- Story spoilers, plot reveals, endings, or full cutscenes. Rockstar issues takedowns on GTA 6
  story content, so set "spoiler": true for these. When spoiler is true the clip will not be posted.
  NOT a spoiler: normal gameplay during a mission, even with subtitles or radio chatter (driving,
  shootouts, chases, fails, WASTED). Only a cinematic cutscene (letterboxed, no player control) or
  a real plot reveal counts. A funny fail in the middle of a mission is exactly what we want.

Rough scale: 9-10 = instant viral moment, 7-8 = strong clip, 5-6 = okay, 1-4 = boring or confusing.
Be honest. A low score is useful.

## Writing rules
- title: at most 60 characters. A curiosity or punchline hook. No clickbait lies: only promise what
  actually happens in the clip. No spoilers.
- caption: one short line about the moment, then credit the streamer exactly as
  "🎥 twitch.tv/<streamer login>", then 3-5 relevant hashtags.
- hashtags: 3-5 strings, each starting with "#", no spaces inside a tag.
- reason: one line explaining the score.

## Output
Reply with JSON only. No markdown, no code fences, no text before or after. Exactly these keys:
{"title": str, "caption": str, "hashtags": [str, ...], "virality_score": number, "reason": str, "spoiler": bool,
 "moment_at": number, "cut_start": number, "cut_end": number}
If you got no frames, leave out moment_at, cut_start and cut_end.
"""


def build_user_message(clip: Clip) -> str:
    chat = clip.chat_sample[-MAX_CHAT_LINES:]
    chat_text = "\n".join(chat) if chat else "(no chat sample)"
    transcript = (clip.transcript or "").strip() or "(empty transcript - probably silence)"
    source = ""
    if (clip.source_url or "").startswith("upload://"):
        source = ("Note: this clip was cut from a video the owner uploaded, around a moment picked "
                  "from the video itself. There was no chat spike, so the moment can be anywhere "
                  "in the clip.\n\n")
    return (
        f"Streamer login: {clip.streamer}\n\n{source}"
        f"Transcript of the clip (what the streamer says):\n{transcript}\n\n"
        f"Chat sample (messages around the moment):\n{chat_text}\n\n"
        "Pick the cut, score the clip as cut, and write the title, caption and hashtags. JSON only."
    )


def build_user_content(clip: Clip, frames: list[tuple[float, str]]) -> str | list[dict]:
    """The first user message: plain text, or text + timestamped frames (base64 JPEGs)."""
    text = build_user_message(clip)
    if not frames:
        return text
    blocks: list[dict] = [{"type": "text", "text": f"{len(frames)} frames from the clip, in order:"}]
    for t, jpeg in frames:
        blocks.append({"type": "text", "text": f"t={t:.1f}s"})
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": jpeg}})
    blocks.append({"type": "text", "text": text})
    return blocks


def build_retry_message(errors: list[str]) -> str:
    bullet_list = "\n".join(f"- {e}" for e in errors)
    return (
        "Your last reply was not valid. Fix these problems:\n"
        f"{bullet_list}\n\n"
        "Reply again with the corrected JSON object only."
    )
