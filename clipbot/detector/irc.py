"""Anonymous, read-only Twitch chat over IRC-on-websockets.

The parsing helpers are pure functions so they're easy to test.
`chat_messages()` is an endless async generator that reconnects by itself.
"""
from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from typing import AsyncIterator

import websockets

log = logging.getLogger(__name__)

IRC_URL = "wss://irc-ws.chat.twitch.tv:443"
MAX_BACKOFF_SECONDS = 60


@dataclass
class ChatMessage:
    channel: str
    user: str
    text: str


def parse_privmsg(line: str) -> ChatMessage | None:
    """Parse one IRC line. Returns a ChatMessage for PRIVMSG lines, else None.

    Example: ':bob!bob@bob.tmi.twitch.tv PRIVMSG #somechannel :KEKW that was great'
    (an optional '@tags ' prefix is ignored)
    """
    line = line.rstrip("\r\n")
    if line.startswith("@"):
        _, _, line = line.partition(" ")
    if not line.startswith(":"):
        return None
    prefix, _, rest = line[1:].partition(" ")
    command, _, rest = rest.partition(" ")
    if command != "PRIVMSG":
        return None
    channel, _, text = rest.partition(" :")
    if not channel.startswith("#") or not text:
        return None
    user = prefix.split("!", 1)[0]
    return ChatMessage(channel=channel[1:].lower(), user=user, text=text)


def pong_for(line: str) -> str | None:
    """If the line is a server PING, return the PONG we must send back."""
    if line.startswith("PING"):
        return "PONG" + line[4:].rstrip("\r\n")
    return None


def login_lines(channels: list[str]) -> list[str]:
    nick = f"justinfan{random.randint(10000, 99999)}"   # anonymous read-only login
    lines = ["PASS SCHMOOPIIE", f"NICK {nick}"]
    lines += [f"JOIN #{c.lower()}" for c in channels]
    return lines


def backoff_delay(attempt: int) -> float:
    """Exponential backoff with jitter: ~1s, 2s, 4s ... capped at 60s."""
    base = min(MAX_BACKOFF_SECONDS, 2 ** attempt)
    return base * random.uniform(0.5, 1.0)


async def chat_messages(channels: list[str], url: str = IRC_URL) -> AsyncIterator[ChatMessage]:
    """Yield chat messages from all channels forever. Reconnects on any error."""
    attempt = 0
    while True:
        try:
            async with websockets.connect(url) as ws:
                for line in login_lines(channels):
                    await ws.send(line)
                log.info("connected to Twitch chat, joined %s", ", ".join(channels))
                async for frame in ws:
                    attempt = 0
                    for line in str(frame).split("\r\n"):
                        if not line:
                            continue
                        if pong := pong_for(line):
                            await ws.send(pong)
                        elif " RECONNECT" in line:
                            raise ConnectionError("server asked us to reconnect")
                        elif msg := parse_privmsg(line):
                            yield msg
                raise ConnectionError("chat connection closed")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # network errors are expected; log and retry
            delay = backoff_delay(attempt)
            attempt += 1
            log.warning("chat connection lost (%s); reconnecting in %.1fs", e, delay)
            await asyncio.sleep(delay)
