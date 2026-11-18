"""Generates fixtures/chat_replay.log (deterministic, seeded).

    python -m clipbot.detector.make_replay_fixture

10 minutes of chat for `allowed_streamer`:
  0:00-10:00  quiet normal chat (~0.4 msg/s)
  3:00        one user spams KEKW for 10s          -> must NOT trigger
  7:00        real hype: ~40 chatters, KEKW/W/CLIP IT -> exactly ONE trigger
A few lines for `no_permission` are mixed in too (same hype) and must be ignored.
"""
from __future__ import annotations

import random
from pathlib import Path

START = 1_700_000_000.0
DURATION = 600
CHANNEL = "allowed_streamer"
OUT = Path("fixtures/chat_replay.log")

NORMAL = [
    "hello chat", "what game is this", "how long has he been live?", "nice play",
    "gg", "that was close", "anyone know the song?", "lol", "first time here",
    "this map is nice", "what rank is he", "back from dinner", "hydrate", "o7",
    "he should go left", "LUL", "chat is slow today", "true", "nah that's wrong",
    "can we get a hype train", "love this stream", "monkaS", "how is he so good",
]
HYPE = [
    "KEKW", "KEKW KEKW KEKW", "W", "W W W", "CLIP IT", "clip that", "OMEGALUL",
    "NO WAY", "LMAO", "Pog", "POGGERS", "OMG", "HOLY", "WHAT WAS THAT",
]


def generate(seed: int = 7) -> list[str]:
    rng = random.Random(seed)
    regulars = [f"viewer{i}" for i in range(25)]
    lines: list[tuple[float, str, str, str]] = []

    # quiet background chat: random gaps averaging 2.5s
    t = 0.0
    while t < DURATION:
        t += rng.expovariate(1 / 2.5)
        lines.append((t, CHANNEL, rng.choice(regulars), rng.choice(NORMAL)))

    # 3:00 single spammer, 25 messages in 10s
    for i in range(25):
        lines.append((180 + i * 0.4, CHANNEL, "spammer_guy", "KEKW KEKW KEKW"))

    # 7:00 real hype: 45 messages from 40 different people over ~10s
    hype_users = [f"hypefan{i}" for i in range(40)]
    for i in range(45):
        user = hype_users[i % len(hype_users)]
        lines.append((420 + rng.uniform(0, 10), CHANNEL, user, rng.choice(HYPE)))

    # a channel we have no permission for: same hype, must be ignored
    for i in range(80):
        lines.append((60 + i * 0.5, "no_permission", f"x{i}", "KEKW CLIP IT"))

    lines.sort(key=lambda x: x[0])
    return [f"{START + ts:.3f}\t{ch}\t{user}\t{text}" for ts, ch, user, text in lines]


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    rows = generate()
    OUT.write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(f"wrote {len(rows)} lines to {OUT}")


if __name__ == "__main__":
    main()
