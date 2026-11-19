import random

from clipbot.config import Thresholds
from clipbot.detector.spike import MIN_HISTORY_WINDOWS, SpikeDetector, is_hype, zscore

T0 = 1_700_000_000.0


def quiet_chat(seconds: float, start: float = 0.0, seed: int = 1):
    """~0.4 msg/s of boring chat from 20 regulars."""
    rng = random.Random(seed)
    t, out = start, []
    while True:
        t += rng.expovariate(1 / 2.5)
        if t >= start + seconds:
            return out
        out.append((t, f"viewer{rng.randrange(20)}", rng.choice(["hi", "nice", "what game", "gg", "lol"])))


def hype_burst(start: float, n: int = 40, users: int = 30):
    msgs = ["KEKW", "W", "CLIP IT", "OMEGALUL", "NO WAY", "W W W"]
    return [(start + i * 0.2, f"fan{i % users}", msgs[i % len(msgs)]) for i in range(n)]


def run(events, thresholds=None):
    det = SpikeDetector("chan", thresholds or Thresholds())
    triggers = []
    for t, user, text in sorted(events):
        trig = det.add(T0 + t, user, text)
        if trig:
            triggers.append(trig)
    last = det.flush(T0 + 10_000)
    return triggers + ([last] if last else [])


def test_quiet_baseline_never_triggers():
    assert run(quiet_chat(900)) == []


def test_real_hype_triggers_with_high_zscore():
    triggers = run(quiet_chat(300) + hype_burst(300))
    assert len(triggers) == 1
    trig = triggers[0]
    assert trig.zscore > Thresholds().spike_zscore
    assert trig.unique_chatters >= Thresholds().min_unique_chatters
    assert trig.hype_ratio >= Thresholds().min_hype_ratio
    assert 0 < len(trig.chat_sample) <= 30
    assert ": " in trig.chat_sample[-1]


def test_single_spammer_does_not_trigger():
    spam = [(300 + i * 0.3, "spammer", "KEKW KEKW KEKW") for i in range(40)]
    assert run(quiet_chat(400) + spam) == []


def test_spammer_would_trigger_without_unique_chatter_rules(monkeypatch):
    """Proves the test above is meaningful: only the unique-chatter rules block it."""
    monkeypatch.setattr("clipbot.detector.spike.UNIQUE_LIFT_MIN", 0)
    spam = [(300 + i * 0.3, "spammer", "KEKW KEKW KEKW") for i in range(40)]
    assert len(run(quiet_chat(400) + spam, Thresholds(min_unique_chatters=1))) == 1


def test_cooldown_blocks_second_trigger():
    events = quiet_chat(400) + hype_burst(300) + hype_burst(360)
    assert len(run(events)) == 1                                       # 2nd burst inside 120s cooldown
    assert len(run(events, Thresholds(cooldown_seconds=30))) == 2     # allowed once cooldown is short


def test_insufficient_baseline_does_not_trigger():
    # hype right at stream start: fewer than MIN_HISTORY_WINDOWS of history
    events = quiet_chat(20) + hype_burst(20)
    assert MIN_HISTORY_WINDOWS * 10 > 20
    assert run(events) == []


def test_low_hype_ratio_does_not_trigger():
    boring = [(300 + i * 0.2, f"fan{i}", "what is happening") for i in range(40)]
    assert run(quiet_chat(300) + boring) == []


def test_is_hype():
    for text in ["KEKW", "W", "clip it", "CLIP THAT", "Pog", "OMEGALUL", "LUL LUL LUL", "NO WAY HE DID THAT"]:
        assert is_hype(text), text
    for text in ["hello chat", "what game is this", "gg", "Nice"]:
        assert not is_hype(text), text


def test_zscore_floor_on_silent_baseline():
    assert zscore(3, [0] * 30) == 3.0   # std floored at 1, no division by zero
    assert zscore(5, []) == 0.0


def test_zscore_measures_the_whole_window_not_the_first_crossing():
    """A big burst must score far above the threshold, not be cut off the moment it crosses it."""
    trig = run(quiet_chat(300) + hype_burst(300, n=45))[0]
    assert trig.count == 45
    assert trig.zscore > 2 * Thresholds().spike_zscore


def test_spike_is_reported_when_the_next_window_starts():
    det = SpikeDetector("chan", Thresholds())
    for t, user, text in sorted(quiet_chat(300) + hype_burst(300)):
        assert det.add(T0 + t, user, text) is None   # still inside the spike window
    assert det.add(T0 + 312, "viewer1", "hi") is not None
