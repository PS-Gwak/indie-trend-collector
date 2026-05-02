"""YouTube signal collector (Phase 2).

Pipeline per game:
    1. search().list(q=game_name, type="video", maxResults=50, order="relevance")
       → batch of video IDs
    2. videos().list(id=",".join(ids), part="snippet,statistics,contentDetails")
       → per-video details (duration, views, channel, publishedAt)
    3. Group by channel → compute series/deep-series metrics
    4. Compute youtube_score via configurable weights (ENV)
    5. Normalize scores across the full game result pool

Caching: 24h file cache (cache.JsonCache), namespaces "youtube_search" /
"youtube_videos".  Cache key = raw API URL + params JSON.

Quota accounting: search.list = 100 units each.  DAILY_API_CAP_YOUTUBE (default
80) caps total search calls per run.  videos.list is cheap (1 unit per call).
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from trend_collector.cache import JsonCache
from trend_collector.config import Settings

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

YT_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
YT_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"

SEARCH_MAX_RESULTS = 50        # max per search.list call
VIDEOS_CHUNK_SIZE = 50         # videos.list accepts ≤50 IDs per call
SERIES_THRESHOLD = 2           # channels_series: ≥N videos
DEEP_SERIES_THRESHOLD = 5      # channels_deep_series: ≥N videos

_ISO8601_DURATION_RE = re.compile(
    r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", re.IGNORECASE
)


# ---------------------------------------------------------------------------
# Duration helper
# ---------------------------------------------------------------------------

def _parse_iso8601_duration(duration: str | None) -> float:
    """Convert ISO 8601 duration string to total seconds.

    Example: "PT5M30S" -> 330.0
    Returns 0.0 on parse failure.
    """
    if not duration:
        return 0.0
    m = _ISO8601_DURATION_RE.search(duration)
    if not m:
        return 0.0
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    return float(hours * 3600 + minutes * 60 + seconds)


# ---------------------------------------------------------------------------
# Low-level API wrappers (with cache)
# ---------------------------------------------------------------------------

def _yt_get(
    cache: JsonCache,
    namespace: str,
    url: str,
    params: dict[str, Any],
) -> dict[str, Any] | None:
    """Cached GET to the YouTube Data API v3.

    Does NOT sleep — YouTube quota is the rate-limiter, not IP throttling.
    Returns parsed JSON dict on success, None on error.
    """
    key = f"{url}?{json.dumps(params, sort_keys=True)}"
    cached = cache.get(namespace, key)
    if cached is not None:
        return cached

    try:
        import requests  # local import to keep module importable without requests
        resp = requests.get(url, params=params, timeout=30)
        resp.raise_for_status()
        payload: dict[str, Any] = resp.json()
        cache.set(namespace, key, payload)
        return payload
    except Exception as exc:
        log.warning("youtube API GET failed url=%s params=%s err=%s", url, params, exc)
        return None


def _search_videos(
    cache: JsonCache,
    api_key: str,
    game_name: str,
) -> list[str]:
    """Call search().list for game_name, return up to 50 video IDs."""
    params = {
        "key": api_key,
        "q": game_name,
        "type": "video",
        "part": "snippet",
        "maxResults": SEARCH_MAX_RESULTS,
        "order": "relevance",
    }
    payload = _yt_get(cache, "youtube_search", YT_SEARCH_URL, params)
    if not payload:
        return []
    items = payload.get("items") or []
    ids: list[str] = []
    for item in items:
        vid_id = (item.get("id") or {}).get("videoId")
        if vid_id:
            ids.append(vid_id)
    return ids


def _fetch_video_details(
    cache: JsonCache,
    api_key: str,
    video_ids: list[str],
) -> list[dict[str, Any]]:
    """Call videos().list in chunks of 50, return raw item list."""
    all_items: list[dict[str, Any]] = []
    for start in range(0, len(video_ids), VIDEOS_CHUNK_SIZE):
        chunk = video_ids[start : start + VIDEOS_CHUNK_SIZE]
        params = {
            "key": api_key,
            "id": ",".join(chunk),
            "part": "snippet,statistics,contentDetails",
        }
        payload = _yt_get(cache, "youtube_videos", YT_VIDEOS_URL, params)
        if payload:
            all_items.extend(payload.get("items") or [])
    return all_items


# ---------------------------------------------------------------------------
# Per-game metric computation
# ---------------------------------------------------------------------------

def _compute_game_row(
    game_name: str,
    video_items: list[dict[str, Any]],
    source_timestamp: str,
) -> dict[str, Any]:
    """Aggregate video details into the per-game metrics row.

    Returns the row dict with all schema fields except youtube_score
    (which is normalized across the full pool).
    """
    # Group videos by channel.
    channel_map: dict[str, dict[str, Any]] = {}
    for item in video_items:
        snippet = item.get("snippet") or {}
        stats = item.get("statistics") or {}
        content = item.get("contentDetails") or {}

        channel_id = snippet.get("channelId") or ""
        channel_title = snippet.get("channelTitle") or ""
        published_at = snippet.get("publishedAt") or ""
        view_count = int(stats.get("viewCount") or 0)
        duration_secs = _parse_iso8601_duration(content.get("duration"))

        if channel_id not in channel_map:
            channel_map[channel_id] = {
                "channel_id": channel_id,
                "channel_title": channel_title,
                "video_count": 0,
                "views_total": 0,
                "duration_seconds": 0.0,
                "published_dates": [],
            }

        ch = channel_map[channel_id]
        ch["video_count"] += 1
        ch["views_total"] += view_count
        ch["duration_seconds"] += duration_secs
        if published_at:
            ch["published_dates"].append(published_at)

    channels_total = len(channel_map)

    # Determine series/deep-series channels.
    series_channels = [ch for ch in channel_map.values() if ch["video_count"] >= SERIES_THRESHOLD]
    deep_series_channels = [ch for ch in channel_map.values() if ch["video_count"] >= DEEP_SERIES_THRESHOLD]

    channels_series = len(series_channels)
    channels_deep_series = len(deep_series_channels)

    series_depth_avg = (
        sum(ch["video_count"] for ch in series_channels) / channels_series
        if channels_series > 0
        else 0.0
    )
    series_ratio = channels_series / channels_total if channels_total > 0 else 0.0

    # series_span_days: first-to-last publishedAt across all series-channel videos.
    all_series_dates: list[datetime] = []
    for ch in series_channels:
        for ds in ch["published_dates"]:
            try:
                dt = datetime.fromisoformat(ds.replace("Z", "+00:00"))
                all_series_dates.append(dt)
            except ValueError:
                pass
    if len(all_series_dates) >= 2:
        all_series_dates.sort()
        series_span_days = (all_series_dates[-1] - all_series_dates[0]).days
    else:
        series_span_days = 0

    # views_per_minute_total: total views / total duration in minutes (series channels only).
    series_views_total = sum(ch["views_total"] for ch in series_channels)
    series_duration_minutes = sum(ch["duration_seconds"] for ch in series_channels) / 60.0
    views_per_minute_total = (
        series_views_total / series_duration_minutes
        if series_duration_minutes > 0
        else 0.0
    )

    # Build the channels detail list for reporting/debugging.
    channels_detail = []
    for ch in sorted(channel_map.values(), key=lambda c: c["views_total"], reverse=True):
        dates = sorted(ch["published_dates"])
        channels_detail.append(
            {
                "channel_id": ch["channel_id"],
                "channel_title": ch["channel_title"],
                "video_count": ch["video_count"],
                "views_total": ch["views_total"],
                "duration_minutes": round(ch["duration_seconds"] / 60.0, 2),
                "first_at": dates[0] if dates else None,
                "last_at": dates[-1] if dates else None,
            }
        )

    return {
        "game_name": game_name,
        "appid": None,
        "channels_total": channels_total,
        "channels_series": channels_series,
        "channels_deep_series": channels_deep_series,
        "series_depth_avg": round(series_depth_avg, 4),
        "series_ratio": round(series_ratio, 4),
        "series_span_days": series_span_days,
        "views_per_minute_total": round(views_per_minute_total, 4),
        "youtube_score": 0.0,  # filled after pool-level normalization
        "video_count": len(video_items),
        "source_timestamp": source_timestamp,
        "channels": channels_detail,
    }


# ---------------------------------------------------------------------------
# Pool-level normalization + scoring
# ---------------------------------------------------------------------------

def _normalize_and_score(rows: list[dict[str, Any]], settings: Settings) -> None:
    """Compute normalized youtube_score in-place over the full row pool.

    Weights are read from ENV (YT_WEIGHT_*) with HANDOFF-defined defaults.
    Normalization: linear scale by max value in pool (0→0, max→1).
    """
    w_total = float(os.getenv("YT_WEIGHT_TOTAL", "0.10"))
    w_series = float(os.getenv("YT_WEIGHT_SERIES", "0.40"))
    w_deep = float(os.getenv("YT_WEIGHT_DEEP", "0.20"))
    w_depth = float(os.getenv("YT_WEIGHT_DEPTH", "0.20"))
    w_ratio = float(os.getenv("YT_WEIGHT_RATIO", "0.10"))

    if not rows:
        return

    def _max_or_1(key: str) -> float:
        val = max((r[key] for r in rows), default=0.0)
        return val if val > 0 else 1.0

    max_total = _max_or_1("channels_total")
    max_series = _max_or_1("channels_series")
    max_deep = _max_or_1("channels_deep_series")
    max_depth = _max_or_1("series_depth_avg")
    max_ratio = _max_or_1("series_ratio")

    for row in rows:
        score = (
            w_total * (row["channels_total"] / max_total)
            + w_series * (row["channels_series"] / max_series)
            + w_deep * (row["channels_deep_series"] / max_deep)
            + w_depth * (row["series_depth_avg"] / max_depth)
            + w_ratio * (row["series_ratio"] / max_ratio)
        )
        row["youtube_score"] = round(score, 6)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def collect_youtube(
    settings: Settings,
    snapshot_dir: Path,
    game_names: list[str],
) -> Path:
    """Phase 2 entry point. Writes youtube.json into snapshot_dir.

    Args:
        settings:     Loaded Settings (expects youtube_api_key field).
        snapshot_dir: Directory where youtube.json is written.
        game_names:   List of game names to query.  If empty, falls back to
                      reading 'name' from steam.json in snapshot_dir.

    Returns:
        Path to the written youtube.json file.
    """
    out = snapshot_dir / "youtube.json"

    # Guard: missing API key → write empty result and return.
    if not settings.youtube_api_key:
        log.warning(
            "YOUTUBE_API_KEY not set — skipping YouTube collection, writing []"
        )
        out.write_text("[]", encoding="utf-8")
        return out

    # Resolve game names fallback from steam.json.
    names = list(game_names)
    if not names:
        steam_path = snapshot_dir / "steam.json"
        if steam_path.exists():
            try:
                steam_rows: list[dict[str, Any]] = json.loads(
                    steam_path.read_text(encoding="utf-8")
                )
                names = [r["name"] for r in steam_rows if r.get("name")]
                log.info(
                    "game_names empty — loaded %d names from steam.json", len(names)
                )
            except (OSError, json.JSONDecodeError, KeyError) as exc:
                log.warning("failed to read steam.json for fallback names: %s", exc)
        if not names:
            log.warning("no game names to process — writing []")
            out.write_text("[]", encoding="utf-8")
            return out

    daily_cap = int(os.getenv("DAILY_API_CAP_YOUTUBE", "80"))
    cache = JsonCache(settings.cache_dir, settings.cache_ttl_hours)
    source_timestamp = datetime.now(timezone.utc).isoformat()

    rows: list[dict[str, Any]] = []
    search_calls = 0

    for game_name in names:
        if search_calls >= daily_cap:
            log.warning(
                "daily quota cap reached (%d search calls) — stopping early, "
                "%d/%d games processed",
                daily_cap,
                len(rows),
                len(names),
            )
            break

        log.info("youtube: searching game=%r (%d/%d)", game_name, len(rows) + 1, len(names))
        try:
            video_ids = _search_videos(cache, settings.youtube_api_key, game_name)
            search_calls += 1

            if not video_ids:
                log.info("youtube: no videos found for %r — skipping", game_name)
                # Still emit an empty row so every game has a record.
                rows.append(
                    _compute_game_row(game_name, [], source_timestamp)
                )
                continue

            video_items = _fetch_video_details(
                cache, settings.youtube_api_key, video_ids
            )
            row = _compute_game_row(game_name, video_items, source_timestamp)
            rows.append(row)

        except Exception as exc:
            log.warning(
                "youtube: unexpected error for game=%r — skipping. err=%s",
                game_name,
                exc,
            )
            continue

    _normalize_and_score(rows, settings)

    rows.sort(key=lambda r: r["youtube_score"], reverse=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info(
        "youtube.json written: rows=%d search_calls=%d cap=%d path=%s",
        len(rows),
        search_calls,
        daily_cap,
        out,
    )
    return out
