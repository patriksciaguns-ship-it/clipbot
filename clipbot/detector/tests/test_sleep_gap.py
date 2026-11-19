"""When the Mac sleeps, queued chat arrives in one burst on wake. That must not count as a spike."""
import asyncio

from clipbot import detector
from clipbot.detector.irc import ChatMessage


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now


def chat_script(clock, gap_before_burst):
    async def messages(channels):
        for i in range(120):                      # 4 minutes of normal chat: 1 message / 2s
            clock.now += 2
            yield ChatMessage("allowed_streamer", f"viewer{i % 15}", "nice drive")
        clock.now += gap_before_burst             # 0 = awake the whole time, 900 = slept 15 min
        for i in range(40):                       # the burst: 40 hype messages from 40 people in 4s
            clock.now += 0.1
            yield ChatMessage("allowed_streamer", f"hype{i}", "KEKW CLIP IT")
        for i in range(10):                       # chat goes on, so the burst's window gets closed
            clock.now += 2
            yield ChatMessage("allowed_streamer", f"viewer{i}", "nice drive")
    return messages


async def run(cfg, monkeypatch, gap):
    clock, triggers = Clock(), []

    def record(cfg_, helix, trig):  # records at hand-off, before the clip task would run
        triggers.append(trig)
        return asyncio.sleep(0)

    monkeypatch.setattr(detector.time, "time", clock.time)
    monkeypatch.setattr(detector, "chat_messages", chat_script(clock, gap))
    monkeypatch.setattr(detector, "handle_trigger", record)
    await detector._watch_chat(cfg, helix=None, channels=["allowed_streamer"])
    return triggers


async def test_real_burst_while_awake_triggers(cfg, monkeypatch):
    assert len(await run(cfg, monkeypatch, gap=0)) == 1


async def test_burst_after_sleep_does_not_trigger(cfg, monkeypatch):
    assert await run(cfg, monkeypatch, gap=900) == []
