"""Phase 5: integrate per-channel snapshots into a single ranked dataset.

Pipeline:
    1. Read steam.json (required) as the universe.
    2. Left-join youtube/twitch/reddit JSON (optional) by game_name (case-insensitive).
    3. Each row gets youtube_score / twitch_score / reddit_score (default 0.0).
       Per-channel scores already arrive normalised to [0, 1] from each
       collector; this module only re-normalises the Steam reviews axis.
    4. composite_score = WEIGHT_STEAM * norm(total_reviews)
                       + WEIGHT_YOUTUBE * youtube_score
                       + WEIGHT_TWITCH  * twitch_score
                       + WEIGHT_REDDIT  * reddit_score
    5. Diff against the most recent earlier snapshot (same parent dir, lower
       date) when available — fills delta_total_reviews / delta_composite_score
       (None for new games or first snapshot).
    6. Sort by composite_score desc, write integrated.json.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from trend_collector.config import Settings

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# IO helpers
# ---------------------------------------------------------------------------

def _read_json_list(path: Path) -> list[dict[str, Any]]:
    """Return list-of-dicts, or [] if the file is missing/unreadable."""
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("integrate: failed to read %s: %s", path, exc)
        return []
    if not isinstance(payload, list):
        log.warning("integrate: %s is not a JSON list -- skipping", path)
        return []
    return [r for r in payload if isinstance(r, dict)]


def _index_by_name(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index a channel snapshot by lowercased game_name."""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = row.get("game_name") or row.get("name")
        if not isinstance(name, str) or not name:
            continue
        out[name.strip().lower()] = row
    return out


# ---------------------------------------------------------------------------
# Normalisation + composite scoring
# ---------------------------------------------------------------------------

def _normalise_reviews(rows: list[dict[str, Any]]) -> dict[int, float]:
    """Map appid -> normalised total_reviews in [0, 1] (max-divide)."""
    review_max = max((int(r.get("total_reviews") or 0) for r in rows), default=0)
    if review_max <= 0:
        return {int(r.get("appid") or 0): 0.0 for r in rows}
    return {
        int(r.get("appid") or 0): (int(r.get("total_reviews") or 0) / review_max)
        for r in rows
    }


def _load_weights() -> dict[str, float]:
    """Read WEIGHT_* from ENV (defaults match .env.example)."""
    return {
        "steam": float(os.getenv("WEIGHT_STEAM", "0.35")),
        "youtube": float(os.getenv("WEIGHT_YOUTUBE", "0.30")),
        "twitch": float(os.getenv("WEIGHT_TWITCH", "0.20")),
        "reddit": float(os.getenv("WEIGHT_REDDIT", "0.15")),
    }


# ---------------------------------------------------------------------------
# Diff against previous snapshot
# ---------------------------------------------------------------------------

def _find_previous_snapshot(snapshot_dir: Path) -> Path | None:
    """Return the most recent earlier snapshot directory under the same parent."""
    parent = snapshot_dir.parent
    if not parent.exists():
        return None
    current = snapshot_dir.name
    candidates = sorted(
        (p for p in parent.iterdir() if p.is_dir() and p.name < current),
        reverse=True,
    )
    return candidates[0] if candidates else None


def _attach_deltas(
    rows: list[dict[str, Any]], previous_dir: Path | None
) -> None:
    """Fill delta_total_reviews / delta_composite_score in-place."""
    if previous_dir is None:
        for row in rows:
            row["delta_total_reviews"] = None
            row["delta_composite_score"] = None
        return

    prev_path = previous_dir / "integrated.json"
    if not prev_path.exists():
        prev_path = previous_dir / "steam.json"

    prev_rows = _read_json_list(prev_path)
    prev_by_appid: dict[int, dict[str, Any]] = {}
    for r in prev_rows:
        appid_raw = r.get("appid")
        if isinstance(appid_raw, int):
            prev_by_appid[appid_raw] = r

    for row in rows:
        appid = row.get("appid")
        prev = prev_by_appid.get(appid) if isinstance(appid, int) else None
        if not prev:
            row["delta_total_reviews"] = None
            row["delta_composite_score"] = None
            continue
        try:
            row["delta_total_reviews"] = int(row.get("total_reviews") or 0) - int(
                prev.get("total_reviews") or 0
            )
        except (TypeError, ValueError):
            row["delta_total_reviews"] = None
        prev_composite = prev.get("composite_score")
        cur_composite = row.get("composite_score")
        if isinstance(prev_composite, (int, float)) and isinstance(
            cur_composite, (int, float)
        ):
            row["delta_composite_score"] = round(
                float(cur_composite) - float(prev_composite), 6
            )
        else:
            row["delta_composite_score"] = None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def integrate(settings: Settings, snapshot_dir: Path) -> Path:
    """Left-join channel snapshots, compute composite_score, write integrated.json.

    Args:
        settings:     Loaded Settings (used for ENV-driven weights).
        snapshot_dir: Directory holding steam.json (+ optional channel JSONs).

    Returns:
        Path to integrated.json.
    """
    _ = settings  # weights are read from env directly; kept for symmetry/future use.
    started = datetime.now(timezone.utc)

    steam_path = snapshot_dir / "steam.json"
    steam_rows = _read_json_list(steam_path)
    if not steam_rows:
        log.error("integrate: steam.json missing or empty -- writing []")
        out = snapshot_dir / "integrated.json"
        out.write_text("[]", encoding="utf-8")
        return out

    yt_index = _index_by_name(_read_json_list(snapshot_dir / "youtube.json"))
    tw_index = _index_by_name(_read_json_list(snapshot_dir / "twitch.json"))
    rd_index = _index_by_name(_read_json_list(snapshot_dir / "reddit.json"))

    log.info(
        "integrate: steam=%d youtube=%d twitch=%d reddit=%d",
        len(steam_rows),
        len(yt_index),
        len(tw_index),
        len(rd_index),
    )

    review_norm = _normalise_reviews(steam_rows)
    weights = _load_weights()

    rows: list[dict[str, Any]] = []
    for steam_row in steam_rows:
        name = (steam_row.get("name") or "").strip()
        key = name.lower()
        appid = int(steam_row.get("appid") or 0)

        yt = yt_index.get(key) or {}
        tw = tw_index.get(key) or {}
        rd = rd_index.get(key) or {}

        youtube_score = float(yt.get("youtube_score") or 0.0)
        twitch_score = float(tw.get("twitch_score") or 0.0)
        reddit_score = float(rd.get("reddit_score") or 0.0)

        composite = (
            weights["steam"] * review_norm.get(appid, 0.0)
            + weights["youtube"] * youtube_score
            + weights["twitch"] * twitch_score
            + weights["reddit"] * reddit_score
        )

        merged = dict(steam_row)
        merged.update(
            {
                "youtube_score": round(youtube_score, 6),
                "twitch_score": round(twitch_score, 6),
                "reddit_score": round(reddit_score, 6),
                "channels_total": yt.get("channels_total"),
                "channels_series": yt.get("channels_series"),
                "channels_deep_series": yt.get("channels_deep_series"),
                "series_depth_avg": yt.get("series_depth_avg"),
                "series_ratio": yt.get("series_ratio"),
                "avg_live_viewers": tw.get("avg_live_viewers"),
                "total_clip_views": tw.get("total_clip_views"),
                "unique_streamers": tw.get("unique_streamers"),
                "broadcast_count": tw.get("broadcast_count"),
                "follower_total_avg": tw.get("follower_total_avg"),
                "reddit_by_window": rd.get("by_window"),
                "composite_score": round(composite, 6),
                "integrated_at": started.isoformat(),
            }
        )
        rows.append(merged)

    previous_dir = _find_previous_snapshot(snapshot_dir)
    _attach_deltas(rows, previous_dir)

    rows.sort(key=lambda r: r.get("composite_score") or 0.0, reverse=True)

    out = snapshot_dir / "integrated.json"
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info(
        "integrate: integrated.json rows=%d previous=%s path=%s",
        len(rows),
        previous_dir.name if previous_dir else None,
        out,
    )
    return out
