"""Reddit mention collector (Phase 4).

Pipeline for each (game, subreddit, time_window) triple:
    1. Check 24-hour file cache (per game / sub / window key).
    2. subreddit.search(query=game_name, sort="relevance", time_filter=<window>,
       limit=100) via praw read-only.
    3. Accumulate posts, total num_comments, total score (upvotes - downvotes).
    4. For the "3m" window, praw only has year/month/week/day time_filter —
       use time_filter="year" and post-filter to the 90-day cutoff.
    5. Compute mention_score = posts + log(upvotes + 1) per (sub, window).
    6. Aggregate totals across all subs; pick 1m totals.mention_score as the
       representative reddit_score; normalise across all games in the same run.
    7. Write snapshot_dir/reddit.json.

Graceful degradation:
    - REDDIT_CLIENT_ID or REDDIT_CLIENT_SECRET missing -> WARNING + empty list.
    - Per-game failure -> skip + WARNING, next game.
    - Per-(sub, window) failure -> skip that cell (zero-fill), continue.
"""

from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from trend_collector.cache import JsonCache
from trend_collector.config import Settings

log = logging.getLogger(__name__)

# Subreddits to search (decision #2-1).
SUBREDDITS: list[str] = [
    "IndieGaming",
    "IndieDev",
    "Steam",
    "pcgaming",
    "gaming",
]

# Time-window definitions.
# key -> (praw time_filter, cutoff_days or None)
# 3m uses year filter then post-filters to 90 days.
WINDOWS: dict[str, tuple[str, int | None]] = {
    "1y": ("year", None),
    "3m": ("year", 90),
    "1m": ("month", None),
    "1w": ("week", None),
}

# praw search returns at most 1000; we keep it at 100 for speed.
SEARCH_LIMIT = 100


def _empty_sub_stats() -> dict[str, int | float]:
    return {"posts": 0, "comments": 0, "upvotes": 0, "mention_score": 0.0}


def _mention_score(posts: int, upvotes: int) -> float:
    return posts + math.log(upvotes + 1)


def _search_sub_window(
    reddit: Any,
    sub_name: str,
    game_name: str,
    window_key: str,
    cache: JsonCache,
) -> dict[str, int | float]:
    """Return stats for one (sub, window) pair.

    Uses 24-hour cache keyed by (game_name, sub_name, window_key).
    Returns zero-filled dict on any failure.
    """
    cache_key = f"reddit|{game_name}|{sub_name}|{window_key}"
    cached = cache.get("reddit_search", cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]

    praw_filter, cutoff_days = WINDOWS[window_key]
    cutoff_ts: float | None = None
    if cutoff_days is not None:
        cutoff_ts = (
            datetime.now(timezone.utc) - timedelta(days=cutoff_days)
        ).timestamp()

    try:
        subreddit = reddit.subreddit(sub_name)
        results = subreddit.search(
            query=game_name,
            sort="relevance",
            time_filter=praw_filter,
            limit=SEARCH_LIMIT,
        )

        total_posts = 0
        total_comments = 0
        total_upvotes = 0

        for submission in results:
            # Post-filter for 3m: skip posts older than 90 days.
            if cutoff_ts is not None and submission.created_utc < cutoff_ts:
                continue
            total_posts += 1
            total_comments += int(submission.num_comments or 0)
            # score = upvotes - downvotes; clamp at 0 to avoid negative log input.
            total_upvotes += max(0, int(submission.score or 0))

        stats: dict[str, int | float] = {
            "posts": total_posts,
            "comments": total_comments,
            "upvotes": total_upvotes,
            "mention_score": _mention_score(total_posts, total_upvotes),
        }
        cache.set("reddit_search", cache_key, stats)
        return stats

    except Exception as exc:  # praw can raise many exception types
        log.warning(
            "reddit search failed sub=%s game=%r window=%s: %s",
            sub_name,
            game_name,
            window_key,
            exc,
        )
        return _empty_sub_stats()


def _collect_game(
    reddit: Any,
    game_name: str,
    cache: JsonCache,
) -> dict[str, Any]:
    """Collect all (sub, window) data for one game.

    Returns a dict shaped like the JSON row spec in HANDOFF §3 Reddit.
    """
    by_window: dict[str, Any] = {}

    for window_key in WINDOWS:
        by_sub: dict[str, dict[str, int | float]] = {}
        for sub in SUBREDDITS:
            by_sub[sub] = _search_sub_window(reddit, sub, game_name, window_key, cache)

        # Aggregate totals across all subs.
        total_posts = sum(v["posts"] for v in by_sub.values())
        total_comments = sum(v["comments"] for v in by_sub.values())
        total_upvotes = sum(v["upvotes"] for v in by_sub.values())
        total_mention_score = _mention_score(total_posts, total_upvotes)

        by_window[window_key] = {
            "by_sub": by_sub,
            "totals": {
                "posts": total_posts,
                "comments": total_comments,
                "upvotes": total_upvotes,
                "mention_score": total_mention_score,
            },
        }

    # Representative signal: 1m totals.mention_score.
    reddit_score_raw: float = by_window["1m"]["totals"]["mention_score"]

    return {
        "game_name": game_name,
        "by_window": by_window,
        "reddit_score": reddit_score_raw,  # normalised across pool after all games collected
        "source_timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _normalise_scores(rows: list[dict[str, Any]]) -> None:
    """Min-max normalise reddit_score in-place across the full game pool."""
    scores = [r["reddit_score"] for r in rows]
    min_s = min(scores, default=0.0)
    max_s = max(scores, default=0.0)
    span = max_s - min_s
    for row in rows:
        if span > 0:
            row["reddit_score"] = round((row["reddit_score"] - min_s) / span, 6)
        else:
            row["reddit_score"] = 0.0


def _load_game_names_from_steam(snapshot_dir: Path) -> list[str]:
    """Fallback: extract game names from steam.json in snapshot_dir."""
    steam_path = snapshot_dir / "steam.json"
    if not steam_path.exists():
        log.warning("steam.json not found at %s -- returning empty game list", steam_path)
        return []
    try:
        data = json.loads(steam_path.read_text(encoding="utf-8"))
        names = [row["name"] for row in data if isinstance(row, dict) and row.get("name")]
        log.info("reddit: loaded %d game names from steam.json (fallback)", len(names))
        return names
    except (OSError, json.JSONDecodeError, KeyError) as exc:
        log.warning("failed to parse steam.json for game names: %s", exc)
        return []


def collect_reddit(
    settings: Settings,
    snapshot_dir: Path,
    game_names: list[str],
) -> Path:
    """Phase 4 entry point. Writes reddit.json into snapshot_dir.

    Args:
        settings: loaded Settings object.
        snapshot_dir: target directory for reddit.json.
        game_names: list of game names to collect Reddit data for.
            If empty, falls back to steam.json in snapshot_dir.

    Returns:
        Path to the written reddit.json file.
    """
    out = snapshot_dir / "reddit.json"

    # Guard: credentials must be set.
    if not settings.reddit_client_id or not settings.reddit_client_secret:
        log.warning(
            "REDDIT_CLIENT_ID or REDDIT_CLIENT_SECRET not set -- skipping Reddit phase"
        )
        out.write_text("[]", encoding="utf-8")
        return out

    # Fallback: load game names from steam.json.
    if not game_names:
        game_names = _load_game_names_from_steam(snapshot_dir)
    if not game_names:
        log.warning("reddit: no game names provided and fallback empty -- writing []")
        out.write_text("[]", encoding="utf-8")
        return out

    # Initialise praw (read-only script app).
    try:
        import praw  # local import so missing praw only fails here, not at module load

        user_agent = settings.reddit_user_agent or "trend-collector/0.1 by PS-Gwak"
        reddit = praw.Reddit(
            client_id=settings.reddit_client_id,
            client_secret=settings.reddit_client_secret,
            user_agent=user_agent,
        )
        reddit.read_only = True
    except Exception as exc:
        log.warning("praw init failed: %s -- skipping Reddit phase", exc)
        out.write_text("[]", encoding="utf-8")
        return out

    cache = JsonCache(settings.cache_dir, settings.cache_ttl_hours)
    started = time.time()

    rows: list[dict[str, Any]] = []
    for idx, game_name in enumerate(game_names, start=1):
        try:
            row = _collect_game(reddit, game_name, cache)
            rows.append(row)
        except Exception as exc:
            log.warning(
                "reddit: skipping game %r (idx=%d): %s", game_name, idx, exc
            )
            continue

        log.info(
            "reddit: %d/%d processed game=%r reddit_score_raw=%.3f",
            idx,
            len(game_names),
            game_name,
            rows[-1]["reddit_score"] if rows else 0.0,
        )

    # Normalise reddit_score across the collected pool.
    if rows:
        _normalise_scores(rows)

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    elapsed = time.time() - started
    log.info(
        "reddit.json written: rows=%d games_attempted=%d cache=%s elapsed=%.1fs path=%s",
        len(rows),
        len(game_names),
        cache.stats.as_dict(),
        elapsed,
        out,
    )
    return out
