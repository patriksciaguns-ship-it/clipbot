"""Chat spike detection. Pure math: no I/O, no wall clock. You pass the timestamps in.

How it works, per channel:
- Time is cut into fixed buckets of `window_seconds` (10s).
- When a bucket is COMPLETE (the first message of the next bucket arrives) we compare its
  message count with the counts of the previous buckets (`baseline_seconds`, 5 min).
  Judging the whole bucket (not the first message that crosses the line) means the z-score
  measures how big the spike really was, so small bumps and real moments look different.
- z-score = (bucket_count - baseline_mean) / baseline_std
- Trigger only if ALL of these hold:
    * enough history (MIN_HISTORY_WINDOWS buckets) so startup never triggers
    * z-score > spike_zscore
    * unique chatters in the bucket >= min_unique_chatters   (one spammer can't trigger)
    * unique chatters are clearly up vs. the baseline        (UNIQUE_LIFT_MIN)
    * share of hype messages >= min_hype_ratio               (KEKW, W, CLIP IT, caps, ...)
    * not inside the per-channel cooldown
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

from clipbot.config import Thresholds

MIN_HISTORY_WINDOWS = 6     # need at least 1 minute of chat before we trust the baseline
UNIQUE_LIFT_MIN = 1.5       # unique chatters must be >= 1.5x the baseline average
CHAT_SAMPLE_SIZE = 30

HYPE_WORDS = {
    "KEKW", "LUL", "LULW", "LOL", "LMAO", "LMFAO", "OMEGALUL", "OMG", "W", "WW", "WWW",
    "POG", "POGU", "POGGERS", "POGCHAMP", "POGSLIDE", "PAGMAN", "PAGCHOMP", "HOLY",
    "INSANE", "CLIP", "CLIPPED", "MONKAS", "MONKAW", "ICANT", "EZ", "WTF", "BRUH",
}
HYPE_PHRASES = ("clip it", "clip that", "clip this", "no way")


def is_hype(text: str) -> bool:
    """True if a chat message looks like a hype reaction."""
    lower = text.lower()
    if any(p in lower for p in HYPE_PHRASES):
        return True
    tokens = text.split()
    if any(t.strip("!?.,").upper() in HYPE_WORDS for t in tokens):
        return True
    # emote spam: the same token 3+ times ("KEKW KEKW KEKW")
    if tokens and max(tokens.count(t) for t in set(tokens)) >= 3:
        return True
    # ALL CAPS shouting, at least 4 letters ("NO WAY HE DID THAT")
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 4 and all(c.isupper() for c in letters)


@dataclass
class Trigger:
    channel: str
    ts: float                 # unix time of the message that triggered
    zscore: float
    count: int                # messages in the current window
    unique_chatters: int
    hype_ratio: float
    chat_sample: list[str]    # last 30 messages, "user: text"


@dataclass
class _Bucket:
    index: int
    count: int = 0
    hype: int = 0
    users: set[str] = field(default_factory=set)


class SpikeDetector:
    """Spike detector for ONE channel. Feed it messages in time order with `add()`."""

    def __init__(self, channel: str, thresholds: Thresholds):
        self.channel = channel
        self.t = thresholds
        self.baseline_windows = max(1, thresholds.baseline_seconds // thresholds.window_seconds)
        self.current: _Bucket | None = None
        self.first_index: int | None = None
        # finished buckets: index -> (message count, unique chatters). Missing index = silent bucket.
        self.history: dict[int, tuple[int, int]] = {}
        self.recent: deque[str] = deque(maxlen=CHAT_SAMPLE_SIZE)
        self.last_trigger_ts: float | None = None

    def add(self, ts: float, user: str, text: str) -> Trigger | None:
        """Record one chat message. Returns a Trigger if the bucket this message closes was a spike."""
        index = int(ts // self.t.window_seconds)
        if self.first_index is None:
            self.first_index = index
        trig = None
        if self.current is None or index != self.current.index:
            trig = self.flush(ts)
            self.current = _Bucket(index)

        b = self.current
        b.count += 1
        b.users.add(user.lower())
        b.hype += is_hype(text)
        self.recent.append(f"{user}: {text}")
        return trig

    def flush(self, ts: float) -> Trigger | None:
        """Judge and close the current bucket (also call this when a replay log ends)."""
        if self.current is None:
            return None
        trig = self._check(ts)
        self._close_current()
        self.current = None
        return trig

    # ---------- internals ----------

    def _close_current(self) -> None:
        if self.current is None:
            return
        self.history[self.current.index] = (self.current.count, len(self.current.users))
        oldest_kept = self.current.index - self.baseline_windows
        for old in [i for i in self.history if i < oldest_kept]:
            del self.history[old]

    def _baseline(self) -> list[tuple[int, int]]:
        """(count, unique) for each previous bucket in the baseline period, 0 for silent ones."""
        cur = self.current.index
        start = max(self.first_index, cur - self.baseline_windows)
        return [self.history.get(i, (0, 0)) for i in range(start, cur)]

    def _check(self, ts: float) -> Trigger | None:
        b = self.current
        if self.last_trigger_ts is not None and ts - self.last_trigger_ts < self.t.cooldown_seconds:
            return None
        baseline = self._baseline()
        if len(baseline) < MIN_HISTORY_WINDOWS:
            return None
        if len(b.users) < self.t.min_unique_chatters:
            return None
        hype_ratio = b.hype / b.count
        if hype_ratio < self.t.min_hype_ratio:
            return None

        z = zscore(b.count, [c for c, _ in baseline])
        if z <= self.t.spike_zscore:
            return None
        avg_unique = sum(u for _, u in baseline) / len(baseline)
        if len(b.users) < UNIQUE_LIFT_MIN * max(avg_unique, 1.0):
            return None

        self.last_trigger_ts = ts
        return Trigger(
            channel=self.channel,
            ts=ts,
            zscore=round(z, 2),
            count=b.count,
            unique_chatters=len(b.users),
            hype_ratio=round(hype_ratio, 2),
            chat_sample=list(self.recent),
        )


def zscore(value: float, history: list[int]) -> float:
    """How many std-devs `value` is above the mean of `history`.

    The std-dev has a floor of max(1, sqrt(mean)) so a dead-quiet baseline
    (all zeros, std 0) doesn't turn 3 messages into an infinite z-score.
    """
    if not history:
        return 0.0
    mean = sum(history) / len(history)
    var = sum((x - mean) ** 2 for x in history) / len(history)
    std = max(math.sqrt(var), math.sqrt(mean), 1.0)
    return (value - mean) / std
