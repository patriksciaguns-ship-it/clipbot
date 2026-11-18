"""One-time Twitch login: gets a user token with clips:edit and saves it to .env.

    python scripts/twitch_auth.py

Needs TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in .env, and https://localhost:3000 as the
OAuth Redirect URL of your Twitch dev app. Nothing needs to run on localhost: after you approve,
the browser shows "can't connect" - that's fine, just copy the URL from the address bar.
"""
from __future__ import annotations

import secrets
import sys
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from dotenv import dotenv_values, set_key

ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
REDIRECT_URI = "https://localhost:3000"
SCOPES = "clips:edit"


def main() -> None:
    env = dotenv_values(ENV_FILE)
    client_id, client_secret = env.get("TWITCH_CLIENT_ID"), env.get("TWITCH_CLIENT_SECRET")
    if not client_id or not client_secret:
        sys.exit(f"Put TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in {ENV_FILE} first.")

    state = secrets.token_urlsafe(16)
    url = "https://id.twitch.tv/oauth2/authorize?" + urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT_URI,
        "scope": SCOPES, "state": state, "force_verify": "true",
    })
    print("1. Your browser is opening Twitch. Log in and click Authorize.")
    print("2. You'll land on a page that says it can't connect. That's expected.")
    print("3. Copy the WHOLE address from the address bar (starts with https://localhost:3000/?code=...)\n")
    print(f"If the browser didn't open, go to:\n{url}\n")
    webbrowser.open(url)

    pasted = input("Paste the address here: ").strip()
    query = parse_qs(urlparse(pasted).query)
    if "error" in query:
        sys.exit(f"Twitch said: {query.get('error_description', query['error'])[0]}")
    if query.get("state", [None])[0] != state:
        sys.exit("That address doesn't match this login attempt (state mismatch). Run the script again.")
    code = query.get("code", [None])[0]
    if not code:
        sys.exit("No ?code= in that address. Copy the full URL from the address bar and try again.")

    resp = httpx.post("https://id.twitch.tv/oauth2/token", data={
        "client_id": client_id, "client_secret": client_secret, "code": code,
        "grant_type": "authorization_code", "redirect_uri": REDIRECT_URI,
    }, timeout=20)
    if resp.status_code != 200:
        sys.exit(f"Token exchange failed ({resp.status_code}): {resp.text}")
    tokens = resp.json()

    check = httpx.get("https://id.twitch.tv/oauth2/validate",
                      headers={"Authorization": f"OAuth {tokens['access_token']}"}, timeout=20).json()
    if "clips:edit" not in check.get("scopes", []):
        sys.exit(f"Token is missing clips:edit (got {check.get('scopes')}). Run again and approve it.")

    set_key(str(ENV_FILE), "TWITCH_USER_TOKEN", tokens["access_token"], quote_mode="never")
    set_key(str(ENV_FILE), "TWITCH_REFRESH_TOKEN", tokens["refresh_token"], quote_mode="never")
    print(f"\nLogged in as {check.get('login')} with clips:edit. Tokens saved to .env.")


if __name__ == "__main__":
    main()
