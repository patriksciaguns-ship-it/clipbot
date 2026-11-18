"""Tiny Twitch Helix client: just the 4 calls the detector needs.

Handles:
- 401 -> refresh the user token once, save it to .env (if env_file is given) and retry
- 429 -> wait until the Ratelimit-Reset time (or back off) and retry
"""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

from clipbot.config import Secrets

log = logging.getLogger(__name__)

HELIX_URL = "https://api.twitch.tv/helix"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"
MAX_RATE_LIMIT_RETRIES = 3


class HelixError(Exception):
    pass


class Helix:
    def __init__(self, secrets: Secrets, client: httpx.AsyncClient | None = None, sleep=asyncio.sleep,
                 env_file: str | None = None):
        self.env_file = env_file           # where refreshed tokens get saved (None = memory only)
        self.client_id = secrets.twitch_client_id
        self.client_secret = secrets.twitch_client_secret
        self.token = secrets.twitch_user_token
        self.refresh_token = secrets.twitch_refresh_token
        self.http = client or httpx.AsyncClient(timeout=20)
        self.sleep = sleep                 # swappable so tests don't really wait
        self._user_ids: dict[str, str] = {}

    async def aclose(self) -> None:
        await self.http.aclose()

    # ---------- the 4 endpoints ----------

    async def get_user_id(self, login: str) -> str:
        """Broadcaster id for a login. Looked up once, then cached."""
        login = login.lower()
        if login not in self._user_ids:
            data = await self._request("GET", "/users", params={"login": login})
            if not data["data"]:
                raise HelixError(f"Twitch user not found: {login}")
            self._user_ids[login] = data["data"][0]["id"]
        return self._user_ids[login]

    async def get_stream(self, user_id: str) -> dict | None:
        """The live stream (has 'viewer_count'), or None if offline."""
        data = await self._request("GET", "/streams", params={"user_id": user_id})
        return data["data"][0] if data["data"] else None

    async def create_clip(self, broadcaster_id: str) -> str:
        """Ask Twitch to make a clip. Returns the new clip id."""
        data = await self._request("POST", "/clips", params={"broadcaster_id": broadcaster_id})
        if not data.get("data"):
            raise HelixError(f"create clip returned no data: {data}")
        return data["data"][0]["id"]

    async def get_clip(self, clip_id: str) -> dict | None:
        data = await self._request("GET", "/clips", params={"id": clip_id})
        return data["data"][0] if data["data"] else None

    async def wait_for_clip(self, clip_id: str, timeout: float = 60, every: float = 5) -> dict | None:
        """Poll until the clip exists (Twitch takes a few seconds). None on timeout."""
        waited = 0.0
        while waited <= timeout:
            clip = await self.get_clip(clip_id)
            if clip:
                return clip
            await self.sleep(every)
            waited += every
        return None

    # ---------- plumbing ----------

    def _headers(self) -> dict[str, str]:
        return {"Client-Id": self.client_id, "Authorization": f"Bearer {self.token}"}

    async def _request(self, method: str, path: str, params: dict | None = None) -> dict:
        refreshed = False
        rate_limit_retries = 0
        while True:
            resp = await self.http.request(method, HELIX_URL + path, params=params, headers=self._headers())

            if resp.status_code == 401 and not refreshed:
                log.warning("Twitch token rejected (401), refreshing it")
                await self._refresh_token()
                refreshed = True
                continue

            if resp.status_code == 429 and rate_limit_retries < MAX_RATE_LIMIT_RETRIES:
                rate_limit_retries += 1
                delay = _rate_limit_delay(resp, rate_limit_retries)
                log.warning("Twitch rate limit hit (429), waiting %.1fs", delay)
                await self.sleep(delay)
                continue

            if resp.status_code >= 400:
                raise HelixError(f"{method} {path} failed: {resp.status_code} {resp.text[:200]}")
            return resp.json()

    async def _refresh_token(self) -> None:
        if not (self.refresh_token and self.client_id and self.client_secret):
            raise HelixError("token expired and no refresh token / client secret to refresh it")
        resp = await self.http.post(TOKEN_URL, data={
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        })
        if resp.status_code != 200:
            raise HelixError(f"token refresh failed: {resp.status_code} {resp.text[:200]}")
        body = resp.json()
        self.token = body["access_token"]
        self.refresh_token = body.get("refresh_token", self.refresh_token)
        if not self.env_file:
            log.warning("Twitch token refreshed (kept in memory only).")
            return
        try:
            from dotenv import set_key
            set_key(self.env_file, "TWITCH_USER_TOKEN", self.token, quote_mode="never")
            set_key(self.env_file, "TWITCH_REFRESH_TOKEN", self.refresh_token, quote_mode="never")
            log.info("Twitch token refreshed and saved to %s", self.env_file)
        except OSError:
            log.exception("Twitch token refreshed but saving to %s failed; it's kept in memory", self.env_file)


def _rate_limit_delay(resp: httpx.Response, attempt: int) -> float:
    """Seconds to wait: until Ratelimit-Reset (unix time) if given, else 2, 4, 8..."""
    reset = resp.headers.get("Ratelimit-Reset")
    if reset:
        try:
            return min(60.0, max(1.0, float(reset) - time.time()))
        except ValueError:
            log.warning("bad Ratelimit-Reset header: %r", reset)
    return float(2 ** attempt)
