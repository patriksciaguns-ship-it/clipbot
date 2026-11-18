"""One-time Twitch login: gets a user token with clips:edit and saves it to .env.

    python scripts/twitch_auth.py

Needs TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in .env. It shows a short code; open the link,
click Authorize, and the tokens are saved automatically (Twitch "device code" login, so no
redirect page is involved).
"""
from __future__ import annotations

import sys
import time
import webbrowser
from pathlib import Path

import httpx
from dotenv import dotenv_values, set_key

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
SCOPES = "clips:edit"


def main() -> None:
    env = dotenv_values(ENV_FILE)
    client_id, client_secret = env.get("TWITCH_CLIENT_ID"), env.get("TWITCH_CLIENT_SECRET")
    if not client_id or not client_secret:
        sys.exit(f"Put TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in {ENV_FILE} first.")

    resp = httpx.post("https://id.twitch.tv/oauth2/device",
                      data={"client_id": client_id, "scopes": SCOPES}, timeout=20)
    if resp.status_code != 200:
        sys.exit(f"Twitch refused to start the login ({resp.status_code}): {resp.text}")
    device = resp.json()

    print(f"\nOpen this link and click Authorize:\n  {device['verification_uri']}")
    print(f"If it asks for a code, type: {device['user_code']}\n")
    webbrowser.open(device["verification_uri"])
    print("Waiting for you to approve", end="", flush=True)

    deadline = time.time() + device["expires_in"]
    while time.time() < deadline:
        time.sleep(device["interval"])
        resp = httpx.post("https://id.twitch.tv/oauth2/token", data={
            "client_id": client_id, "client_secret": client_secret, "scopes": SCOPES,
            "device_code": device["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        }, timeout=20)
        if resp.status_code == 200:
            break
        message = resp.json().get("message", resp.text)
        if message != "authorization_pending":
            sys.exit(f"\nLogin stopped: {message}")
        print(".", end="", flush=True)
    else:
        sys.exit("\nThe code expired. Run the script again.")

    tokens = resp.json()
    check = httpx.get("https://id.twitch.tv/oauth2/validate",
                      headers={"Authorization": f"OAuth {tokens['access_token']}"}, timeout=20).json()
    set_key(str(ENV_FILE), "TWITCH_USER_TOKEN", tokens["access_token"], quote_mode="never")
    set_key(str(ENV_FILE), "TWITCH_REFRESH_TOKEN", tokens["refresh_token"], quote_mode="never")
    print(f"\nLogged in as {check.get('login')} with {check.get('scopes')}. Tokens saved to .env.")


if __name__ == "__main__":
    main()
