"""Twitch Helix collector (Phase 3).

Pipeline per game:
    1. Resolve Twitch game_id via GET /helix/games?name=<name>.
    2. Fetch live streams (GET /helix/streams?game_id=...) with pagination
       -> avg_live_viewers, unique_streamers, broadcast_count.
    3. Fetch clips (GET /helix/clips?game_id=...) from last 7 days
       -> total_clip_views.
    4. Per-streamer follower count is NOT fetched here. The /channels/followers
       endpoint requires a user OAuth token with `moderator:read:followers`
       (Twitch 2023 policy); app-only tokens always 401/403, so calling it
       would only waste the daily cap. follower_count / follower_total_avg
       are reported as null to mean "not measured under app auth". Wire this
       up from the broadcaster's user token if/when one is provisioned.
    5. Normalize composite twitch_score across all collected games.

All HTTP calls are cached (24 h default). Daily API cap tracked per session.
Missing TWITCH_CLIENT_ID or TWITCH_CLIENT_SECRET -> WARNING + return empty list.
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from trend_collector.cache import JsonCache
from trend_collector.config import Settings

log = logging.getLogger(__name__)

# Helix base URL
HELIX_BASE = "https://api.twitch.tv/helix"
TOKEN_URL = "https://id.twitch.tv/oauth2/token"

HTTP_TIMEOUT = 20
HELIX_SLEEP = 0.3          # polite sleep between non-cached calls
CLIPS_WINDOW_DAYS = 7
MAX_PAGE_SIZE = 100        # Helix first= max


def _get_app_token(
    cache: JsonCache,
    client_id: str,
    client_secret: str,
) -> str | None:
    """Fetch (or return cached) app access token via client_credentials grant."""
    cached = cache.get("twitch_token", "app_token")
    if cached and isinstance(cached, str):
        return cached

    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "client_credentials",
            },
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        log.error("twitch token request failed: %s", exc)
        return None

    token = data.get("access_token")
    if not token:
        log.error("twitch token response missing access_token: %s", data)
        return None

    # Cache with token TTL from response; default 24 h if missing.
    expires_in = int(data.get("expires_in", 86400))
    # JsonCache uses its own TTL; store independently with explicit expiry hint.
    # We store the token string; cache TTL handles invalidation.
    cache.set("twitch_token", "app_token", token)
    log.debug("twitch app token acquired, expires_in=%d s", expires_in)
    return token


def _helix_get(
    cache: JsonCache,
    call_counter: list[int],
    daily_cap: int,
    headers: dict[str, str],
    endpoint: str,
    params: dict[str, Any],
) -> dict[str, Any] | None:
    """GET a Helix endpoint with caching + daily cap enforcement."""
    namespace = "twitch_" + endpoint.lstrip("/").replace("/", "_")
    cache_key = f"{endpoint}?{json.dumps(params, sort_keys=True)}"

    cached = cache.get(namespace, cache_key)
    if cached is not None:
        return cached

    if call_counter[0] >= daily_cap:
        log.warning("twitch daily cap %d reached -- skipping %s", daily_cap, endpoint)
        return None

    url = HELIX_BASE + endpoint
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=HTTP_TIMEOUT)
    except requests.RequestException as exc:
        log.warning("helix GET %s failed: %s", endpoint, exc)
        return None

    call_counter[0] += 1
    time.sleep(HELIX_SLEEP)

    if resp.status_code in (401, 403):
        log.warning("helix GET %s -> HTTP %d (auth/permission)", endpoint, resp.status_code)
        return None
    try:
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("helix GET %s error: %s", endpoint, exc)
        return None

    cache.set(namespace, cache_key, data)
    return data


def _resolve_game_id(
    cache: JsonCache,
    call_counter: list[int],
    daily_cap: int,
    headers: dict[str, str],
    game_name: str,
) -> str | None:
    """Resolve Twitch game_id for the given game_name. None if not found."""
    data = _helix_get(
        cache, call_counter, daily_cap, headers,
        "/games", {"name": game_name},
    )
    if not data:
        return None
    items = data.get("data") or []
    if not items:
        log.info("twitch: game not found: %r", game_name)
        return None
    return str(items[0].get("id", ""))


def _fetch_all_pages(
    cache: JsonCache,
    call_counter: list[int],
    daily_cap: int,
    headers: dict[str, str],
    endpoint: str,
    base_params: dict[str, Any],
) -> list[dict[str, Any]]:
    """Paginate Helix endpoint collecting all items until no cursor or cap hit."""
    results: list[dict[str, Any]] = []
    cursor: str | None = None

    while True:
        params = dict(base_params)
        if cursor:
            params["after"] = cursor

        data = _helix_get(cache, call_counter, daily_cap, headers, endpoint, params)
        if not data:
            break

        items = data.get("data") or []
        results.extend(items)

        pagination = data.get("pagination") or {}
        cursor = pagination.get("cursor")
        if not cursor or not items:
            break

    return results


def _fetch_streams(
    cache: JsonCache,
    call_counter: list[int],
    daily_cap: int,
    headers: dict[str, str],
    game_id: str,
) -> list[dict[str, Any]]:
    """Fetch all live streams for a game_id."""
    return _fetch_all_pages(
        cache, call_counter, daily_cap, headers,
        "/streams",
        {"game_id": game_id, "first": MAX_PAGE_SIZE},
    )


def _fetch_clips(
    cache: JsonCache,
    call_counter: list[int],
    daily_cap: int,
    headers: dict[str, str],
    game_id: str,
    started_at: str,
) -> list[dict[str, Any]]:
    """Fetch clips for a game_id within the past 7 days."""
    return _fetch_all_pages(
        cache, call_counter, daily_cap, headers,
        "/clips",
        {"game_id": game_id, "started_at": started_at, "first": MAX_PAGE_SIZE},
    )


def _normalize(values: list[float]) -> list[float]:
    """Min-max normalize a list of floats to [0, 1]."""
    if not values:
        return values
    lo, hi = min(values), max(values)
    if hi == lo:
        return [1.0 if v > 0 else 0.0 for v in values]
    return [(v - lo) / (hi - lo) for v in values]


def _compute_twitch_scores(rows: list[dict[str, Any]]) -> None:
    """Add twitch_score (0-1) to each row in-place using composite normalization."""
    if not rows:
        return

    # Component 1: avg_live_viewers (raw float)
    viewers = [float(r.get("avg_live_viewers") or 0) for r in rows]
    # Component 2: log(total_clip_views + 1)
    log_clips = [math.log1p(float(r.get("total_clip_views") or 0)) for r in rows]

    norm_viewers = _normalize(viewers)
    norm_clips = _normalize(log_clips)

    for row, nv, nc in zip(rows, norm_viewers, norm_clips):
        row["twitch_score"] = round(0.5 * nv + 0.5 * nc, 6)


def _process_game(
    game_name: str,
    cache: JsonCache,
    call_counter: list[int],
    daily_cap: int,
    headers: dict[str, str],
    source_timestamp: str,
    clips_started_at: str,
) -> dict[str, Any] | None:
    """Collect all Twitch metrics for one game. Returns None to skip."""
    if call_counter[0] >= daily_cap:
        log.warning("twitch daily cap reached before processing %r -- skipping", game_name)
        return None

    game_id = _resolve_game_id(cache, call_counter, daily_cap, headers, game_name)
    if game_id is None:
        log.info("twitch: no game_id for %r -- skip", game_name)
        return None

    # Fetch live streams.
    try:
        streams = _fetch_streams(cache, call_counter, daily_cap, headers, game_id)
    except Exception as exc:
        log.warning("twitch: streams fetch failed for %r: %s -- skip", game_name, exc)
        return None

    # Compute stream metrics.
    viewer_counts = [int(s.get("viewer_count") or 0) for s in streams]
    avg_live_viewers = (
        round(sum(viewer_counts) / len(viewer_counts), 2) if viewer_counts else 0.0
    )
    unique_streamers = len({s.get("user_id") for s in streams if s.get("user_id")})
    broadcast_count = len(streams)

    # Per-streamer follower count (HANDOFF §3 5th metric) requires a user
    # OAuth token with `moderator:read:followers` scope (Twitch policy change,
    # 2023). Application access tokens (client_credentials) always get 401/403
    # on /channels/followers, so calling it would just burn daily-cap budget.
    # We surface follower fields as None to flag "not measured under app auth"
    # rather than silently writing 0 (which would be indistinguishable from
    # a real channel with zero followers).
    stream_details: list[dict[str, Any]] = []
    for stream in streams:
        user_id = str(stream.get("user_id") or "")
        viewer_count = int(stream.get("viewer_count") or 0)
        stream_details.append(
            {
                "user_id": user_id,
                "user_name": stream.get("user_name") or "",
                "viewer_count": viewer_count,
                "follower_count": None,
            }
        )

    follower_total_avg: float | None = None

    # Fetch clips.
    try:
        clips = _fetch_clips(
            cache, call_counter, daily_cap, headers, game_id, clips_started_at
        )
    except Exception as exc:
        log.warning("twitch: clips fetch failed for %r: %s -- continuing with 0", game_name, exc)
        clips = []

    total_clip_views = sum(int(c.get("view_count") or 0) for c in clips)

    log.info(
        "twitch: %r -> streams=%d avg_viewers=%.1f clips=%d clip_views=%d api_calls=%d",
        game_name,
        broadcast_count,
        avg_live_viewers,
        len(clips),
        total_clip_views,
        call_counter[0],
    )

    return {
        "game_name": game_name,
        "twitch_game_id": game_id,
        "avg_live_viewers": avg_live_viewers,
        "total_clip_views": total_clip_views,
        "unique_streamers": unique_streamers,
        "broadcast_count": broadcast_count,
        "follower_total_avg": follower_total_avg,
        "twitch_score": 0.0,   # filled by _compute_twitch_scores after all games
        "source_timestamp": source_timestamp,
        "streams": stream_details,
    }


def _load_game_names_from_steam(snapshot_dir: Path) -> list[str]:
    """Fallback: read game names from steam.json in snapshot_dir."""
    steam_path = snapshot_dir / "steam.json"
    if not steam_path.exists():
        log.warning("twitch fallback: steam.json not found at %s", steam_path)
        return []
    try:
        rows = json.loads(steam_path.read_text(encoding="utf-8"))
        names = [r.get("name") for r in rows if isinstance(r, dict) and r.get("name")]
        log.info("twitch fallback: loaded %d game names from steam.json", len(names))
        return names
    except (OSError, json.JSONDecodeError) as exc:
        log.error("twitch fallback: failed to read steam.json: %s", exc)
        return []


def collect_twitch(
    settings: Settings,
    snapshot_dir: Path,
    game_names: list[str],
) -> Path:
    """Phase 3 entry point. Writes twitch.json into snapshot_dir.

    Args:
        settings:      Loaded Settings (needs twitch_client_id / twitch_client_secret).
        snapshot_dir:  Directory where twitch.json will be written.
        game_names:    List of game names to query. Falls back to steam.json if empty.

    Returns:
        Path to the written twitch.json file.
    """
    out = snapshot_dir / "twitch.json"

    # Guard: credentials required.
    if not settings.twitch_client_id or not settings.twitch_client_secret:
        log.warning(
            "TWITCH_CLIENT_ID or TWITCH_CLIENT_SECRET not set -- skipping Twitch collection"
        )
        out.write_text("[]", encoding="utf-8")
        return out

    # Fallback game list.
    names = game_names if game_names else _load_game_names_from_steam(snapshot_dir)
    if not names:
        log.warning("twitch: no game names provided and steam.json empty -- writing []")
        out.write_text("[]", encoding="utf-8")
        return out

    cache = JsonCache(settings.cache_dir, settings.cache_ttl_hours)
    daily_cap = int(os.getenv("DAILY_API_CAP_TWITCH", "500"))
    call_counter: list[int] = [0]  # mutable int box for pass-by-reference

    # Acquire app access token.
    token = _get_app_token(cache, settings.twitch_client_id, settings.twitch_client_secret)
    if not token:
        log.error("twitch: could not obtain app access token -- aborting")
        out.write_text("[]", encoding="utf-8")
        return out

    headers = {
        "Client-Id": settings.twitch_client_id,
        "Authorization": f"Bearer {token}",
    }

    source_timestamp = datetime.now(timezone.utc).isoformat()
    clips_started_at = (
        datetime.now(timezone.utc) - timedelta(days=CLIPS_WINDOW_DAYS)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    rows: list[dict[str, Any]] = []
    for game_name in names:
        if call_counter[0] >= daily_cap:
            log.warning(
                "twitch: daily cap %d exhausted after %d/%d games",
                daily_cap,
                len(rows),
                len(names),
            )
            break
        try:
            row = _process_game(
                game_name,
                cache,
                call_counter,
                daily_cap,
                headers,
                source_timestamp,
                clips_started_at,
            )
        except Exception as exc:
            log.warning("twitch: unexpected error for %r: %s -- skip", game_name, exc)
            row = None

        if row is not None:
            rows.append(row)

    # Normalize composite score across all collected rows.
    _compute_twitch_scores(rows)

    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info(
        "twitch.json written: games=%d api_calls=%d/%d path=%s",
        len(rows),
        call_counter[0],
        daily_cap,
        out,
    )
    return out
