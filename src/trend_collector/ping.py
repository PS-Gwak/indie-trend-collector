"""Channel health-check sub-command.

Probes Steam Storefront + SteamSpy unconditionally; YouTube/Twitch/Reddit
only when their credentials are present in the loaded Settings.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import requests

from trend_collector.config import Settings

log = logging.getLogger(__name__)

STEAM_PROBE_APPID = 730  # CSGO -- always exists
STEAMSPY_PROBE_URL = "https://steamspy.com/api.php?request=top100in2weeks"
STORE_PROBE_URL = (
    "https://store.steampowered.com/api/appdetails"
    f"?appids={STEAM_PROBE_APPID}&cc=us&l=english"
)
YOUTUBE_PROBE_URL = "https://www.googleapis.com/youtube/v3/search"
TWITCH_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
HTTP_TIMEOUT = 15


@dataclass
class PingResult:
    channel: str
    ok: bool
    detail: str


def _ping_steam_storefront() -> PingResult:
    try:
        resp = requests.get(STORE_PROBE_URL, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        body = resp.json()
        success = body.get(str(STEAM_PROBE_APPID), {}).get("success", False)
        if not success:
            return PingResult("steam-storefront", False, "appdetails returned success=false")
        name = body[str(STEAM_PROBE_APPID)]["data"].get("name", "?")
        return PingResult("steam-storefront", True, f"appid={STEAM_PROBE_APPID} -> {name}")
    except (requests.RequestException, ValueError, KeyError) as exc:
        return PingResult("steam-storefront", False, f"{type(exc).__name__}: {exc}")


def _ping_steamspy() -> PingResult:
    try:
        resp = requests.get(STEAMSPY_PROBE_URL, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict) or not body:
            return PingResult("steamspy", False, "empty/invalid JSON")
        return PingResult("steamspy", True, f"top100in2weeks rows={len(body)}")
    except (requests.RequestException, ValueError) as exc:
        return PingResult("steamspy", False, f"{type(exc).__name__}: {exc}")


def _ping_youtube(api_key: str) -> PingResult:
    if not api_key:
        return PingResult("youtube", False, "key not set")
    try:
        resp = requests.get(
            YOUTUBE_PROBE_URL,
            params={
                "part": "snippet",
                "q": "test",
                "maxResults": 1,
                "key": api_key,
            },
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            return PingResult("youtube", False, f"HTTP {resp.status_code}")
        body = resp.json()
        items = body.get("items") or []
        return PingResult("youtube", True, f"items={len(items)}")
    except (requests.RequestException, ValueError) as exc:
        return PingResult("youtube", False, f"{type(exc).__name__}: {exc}")


def _ping_twitch(client_id: str, client_secret: str) -> PingResult:
    if not client_id or not client_secret:
        return PingResult("twitch", False, "key not set")
    try:
        resp = requests.post(
            TWITCH_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "client_credentials",
            },
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            return PingResult("twitch", False, f"HTTP {resp.status_code}")
        body = resp.json()
        if "access_token" not in body:
            return PingResult("twitch", False, "no access_token in response")
        return PingResult("twitch", True, f"token expires_in={body.get('expires_in')}")
    except (requests.RequestException, ValueError) as exc:
        return PingResult("twitch", False, f"{type(exc).__name__}: {exc}")


def _ping_reddit(client_id: str, client_secret: str, user_agent: str) -> PingResult:
    if not client_id or not client_secret:
        return PingResult("reddit", False, "key not set")
    try:
        import praw  # local import: praw is only required when reddit phase runs
    except ImportError as exc:
        return PingResult("reddit", False, f"praw not installed: {exc}")
    try:
        reddit = praw.Reddit(
            client_id=client_id,
            client_secret=client_secret,
            user_agent=user_agent or "trend-collector/0.1 by PS-Gwak",
        )
        reddit.read_only = True
        name = reddit.subreddit("test").display_name
        return PingResult("reddit", True, f"subreddit('test')={name}")
    except Exception as exc:  # praw raises a wide variety of typed errors
        return PingResult("reddit", False, f"{type(exc).__name__}: {exc}")


def run_ping(settings: Settings) -> int:
    """Run ping on all channels, print results, return exit code."""
    results: list[PingResult] = [
        _ping_steam_storefront(),
        _ping_steamspy(),
        _ping_youtube(settings.youtube_api_key),
        _ping_twitch(settings.twitch_client_id, settings.twitch_client_secret),
        _ping_reddit(
            settings.reddit_client_id,
            settings.reddit_client_secret,
            settings.reddit_user_agent,
        ),
    ]

    print("=== trend-collector ping ===")
    fail = 0
    for r in results:
        mark = "OK " if r.ok else "ERR"
        print(f"  [{mark}] {r.channel}: {r.detail}")
        if not r.ok:
            fail += 1

    print(f"=== summary: {len(results) - fail}/{len(results)} channels OK ===")
    return 0 if fail == 0 else 1
