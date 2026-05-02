"""Steam universe collector (Phase 1).

Pipeline:
    1. SteamSpy `tag=Indie` for the indie candidate pool (~50K rows).
    2. Sort by SteamSpy owners estimate (high to low), take top N.
    3. Storefront `appdetails` (price, demo, early_access, release_date,
       genres, languages). SteamSpy `appdetails` does NOT carry release_date,
       so the cheap pre-filter happens here. Drop on:
         - type != game
         - coming_soon
         - "Indie" not in genres
         - release_date older than RECENT_WINDOW_DAYS
    4. For survivors: Storefront `appreviews` for the review counts and
       SteamSpy `appdetails` for tag votes (tag enrichment is best-effort).
    5. Sort by total_reviews desc, take top FINAL_TOP_N.

All HTTP calls go through `_fetch_json()` which adds caching + sleep.
Cache hit -> sleep skipped.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import requests

from trend_collector.cache import JsonCache
from trend_collector.config import Settings
from trend_collector.pricing import price_bucket, price_perception

log = logging.getLogger(__name__)

STEAMSPY_API_URL = "https://steamspy.com/api.php"
STORE_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STORE_REVIEWS_URL = "https://store.steampowered.com/appreviews/{appid}"
STORE_SEARCH_URL = "https://store.steampowered.com/search/results/"

# Well-known Steam IDs.
TAG_INDIE = 492
CATEGORY_GAMES = 998
# Filter biases toward proven hits ("잘 팔리고 주목받는"); the 1y window
# carves out the recent slice afterwards.
SEARCH_FILTER = "globaltopsellers"

# Extracts (appid, title) pairs from the search results HTML in document order.
_APPID_TITLE_RE = re.compile(
    r'data-ds-appid="(\d+)".*?<span class="title">([^<]+)</span>',
    re.DOTALL,
)

# SteamSpy appdetails: 1 req/sec.
# Storefront: ~0.66 req/sec safe ceiling -> 1.5s between calls.
STEAMSPY_DETAIL_SLEEP = 1.05
STORE_SLEEP = 1.5
HTTP_TIMEOUT = 30

# Phase 1 sizing
PRE_FILTER_CANDIDATE_LIMIT = 600  # Storefront appdetails calls
FINAL_TOP_N = 200
RECENT_WINDOW_DAYS = 365
PROGRESS_EVERY = 10


def _fetch_json(
    cache: JsonCache,
    namespace: str,
    url: str,
    params: dict[str, Any] | None,
    sleep_seconds: float,
    timeout: int = HTTP_TIMEOUT,
    retries: int = 1,
) -> Any | None:
    """GET JSON with cache + post-call sleep (skipped on cache hit)."""
    key = f"{url}?{json.dumps(params, sort_keys=True) if params else ''}"
    cached = cache.get(namespace, key)
    if cached is not None:
        return cached

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            payload = resp.json()
            cache.set(namespace, key, payload)
            time.sleep(sleep_seconds)
            return payload
        except (requests.RequestException, ValueError) as exc:
            last_err = exc
            log.warning(
                "fetch failed (attempt %d/%d): %s params=%s err=%s",
                attempt,
                retries,
                url,
                params,
                exc,
            )
            time.sleep(sleep_seconds * attempt)
    log.error("fetch giving up: %s params=%s last_err=%s", url, params, last_err)
    return None


def _parse_owners_midpoint(owners: str | None) -> int:
    """SteamSpy owners format: '20,000 .. 50,000'. Use midpoint."""
    if not owners:
        return 0
    try:
        lo_s, hi_s = owners.split("..")
        lo = int(lo_s.replace(",", "").strip())
        hi = int(hi_s.replace(",", "").strip())
        return (lo + hi) // 2
    except (ValueError, AttributeError):
        return 0


def _parse_release_date(raw: str | None) -> datetime | None:
    """SteamSpy uses 'Oct 15, 2025'; Storefront uses '15 Oct, 2025' or similar."""
    if not raw:
        return None
    formats = ("%b %d, %Y", "%d %b, %Y", "%B %d, %Y", "%d %B, %Y", "%Y-%m-%d")
    for fmt in formats:
        try:
            return datetime.strptime(raw.strip(), fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _has_indie_tag(tags: dict[str, int] | list[str] | None) -> bool:
    if not tags:
        return False
    if isinstance(tags, dict):
        return any(t.lower() == "indie" for t in tags.keys())
    return any(t.lower() == "indie" for t in tags)


def _top_tags(tags: dict[str, int] | list[str] | None, n: int = 5) -> list[str]:
    if not tags:
        return []
    if isinstance(tags, dict):
        ranked = sorted(tags.items(), key=lambda kv: kv[1], reverse=True)
        return [name for name, _votes in ranked[:n]]
    return list(tags)[:n]


def _fetch_indie_pool(cache: JsonCache, target_size: int) -> list[dict[str, Any]]:
    """Page Storefront search for indie top-sellers up to target_size.

    Storefront's `tag=492 (Indie)` + `category1=998 (Games)` +
    `filter=globaltopsellers` gives an ordered, deduped list of indie hits;
    we then carve out the recent slice with the 1y release-date window in
    the per-game enrichment step.
    """
    log.info("storefront search: indie top-sellers, target=%d", target_size)
    page_size = 50
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    for start in range(0, target_size, page_size):
        params = {
            "query": "",
            "tags": TAG_INDIE,
            "category1": CATEGORY_GAMES,
            "filter": SEARCH_FILTER,
            "supportedlang": "english",
            "infinite": 1,
            "start": start,
            "count": page_size,
        }
        payload = _fetch_json(
            cache,
            namespace="store_search",
            url=STORE_SEARCH_URL,
            params=params,
            sleep_seconds=STORE_SLEEP,
        )
        if not isinstance(payload, dict):
            break
        html = payload.get("results_html") or ""
        page_added = 0
        for m in _APPID_TITLE_RE.finditer(html):
            appid = int(m.group(1))
            if appid in seen:
                continue
            seen.add(appid)
            rows.append(
                {
                    "appid": appid,
                    "name": m.group(2).strip(),
                    "owners_raw": None,
                    "owners_estimate": 0,  # filled later via SteamSpy detail
                }
            )
            page_added += 1
        if page_added == 0:
            log.info("storefront search: page start=%d empty -- stop", start)
            break
    log.info("storefront search: candidates=%d", len(rows))
    return rows


def _fetch_steamspy_detail(cache: JsonCache, appid: int) -> dict[str, Any] | None:
    return _fetch_json(
        cache,
        namespace="steamspy_detail",
        url=STEAMSPY_API_URL,
        params={"request": "appdetails", "appid": appid},
        sleep_seconds=STEAMSPY_DETAIL_SLEEP,
    )


def _fetch_store_detail(cache: JsonCache, appid: int) -> dict[str, Any] | None:
    payload = _fetch_json(
        cache,
        namespace="store_appdetails",
        url=STORE_APPDETAILS_URL,
        params={"appids": appid, "cc": "us", "l": "english"},
        sleep_seconds=STORE_SLEEP,
    )
    if not isinstance(payload, dict):
        return None
    entry = payload.get(str(appid)) or {}
    if not entry.get("success"):
        return None
    data = entry.get("data")
    return data if isinstance(data, dict) else None


def _fetch_store_reviews(cache: JsonCache, appid: int) -> dict[str, Any] | None:
    payload = _fetch_json(
        cache,
        namespace="store_reviews",
        url=STORE_REVIEWS_URL.format(appid=appid),
        params={
            "json": 1,
            "language": "all",
            "purchase_type": "all",
            "num_per_page": 0,
        },
        sleep_seconds=STORE_SLEEP,
    )
    if not isinstance(payload, dict) or payload.get("success") != 1:
        return None
    summary = payload.get("query_summary")
    return summary if isinstance(summary, dict) else None


def _passes_storefront_filter(
    store_detail: dict[str, Any] | None, cutoff: datetime
) -> tuple[bool, str]:
    """Cheap filter against Storefront appdetails: type/coming_soon/indie/recency."""
    if not store_detail:
        return False, "store_appdetails_miss"
    if (store_detail.get("type") or "game") != "game":
        return False, f"type={store_detail.get('type')}"
    release_obj = store_detail.get("release_date") or {}
    if release_obj.get("coming_soon"):
        return False, "coming_soon"
    genres_raw = store_detail.get("genres") or []
    genre_names = [
        (g.get("description") or "").lower()
        for g in genres_raw
        if isinstance(g, dict)
    ]
    if "indie" not in genre_names:
        return False, "no_indie_genre"
    release = _parse_release_date(release_obj.get("date"))
    if release is None:
        return False, "unparseable_release_date"
    if release < cutoff:
        return False, "older_than_1y"
    return True, ""


def _build_row(
    candidate: dict[str, Any],
    spy_detail: dict[str, Any],
    store_detail: dict[str, Any],
    review_summary: dict[str, Any],
    source_timestamp: str,
) -> dict[str, Any]:
    """Stitch the three sources into the final schema row."""
    appid = candidate["appid"]
    name = store_detail.get("name") or spy_detail.get("name") or candidate.get("name") or ""

    # Price (MSRP / initial)
    price_overview = store_detail.get("price_overview") or {}
    is_free = bool(store_detail.get("is_free"))
    if is_free or not price_overview:
        price_usd: float | None = 0.0 if is_free else None
    else:
        initial_cents = price_overview.get("initial")
        price_usd = round(initial_cents / 100, 2) if isinstance(initial_cents, int) else None

    # Storefront exposes demos as a separate top-level array, not as a
    # "category". Each entry is {"appid": <demo_appid>, "description": ...}.
    demos = store_detail.get("demos")
    has_demo = bool(demos) if isinstance(demos, list) else False

    genres_raw = store_detail.get("genres") or []
    genre_names: list[str] = [
        g.get("description", "") for g in genres_raw if isinstance(g, dict)
    ]
    is_early_access = any(g.lower() == "early access" for g in genre_names)
    is_indie = any(g.lower() == "indie" for g in genre_names) or _has_indie_tag(
        spy_detail.get("tags")
    )

    release_obj = store_detail.get("release_date") or {}
    release_date = release_obj.get("date") or spy_detail.get("release_date") or ""

    supported_languages = store_detail.get("supported_languages") or ""

    total_reviews = int(review_summary.get("total_reviews") or 0)
    total_positive = int(review_summary.get("total_positive") or 0)
    review_score_desc = review_summary.get("review_score_desc") or ""
    positive_pct = (
        round((total_positive / total_reviews) * 100, 2) if total_reviews else 0.0
    )

    return {
        "appid": appid,
        "name": name,
        "price_usd": price_usd,
        "price_bucket": price_bucket(price_usd),
        "price_perception": price_perception(price_usd),
        "total_reviews": total_reviews,
        "review_score_desc": review_score_desc,
        "positive_review_pct": positive_pct,
        "has_demo": has_demo,
        "is_early_access": is_early_access,
        "release_date": release_date,
        "is_indie": is_indie,
        "tags": _top_tags(spy_detail.get("tags"), n=5),
        "genres": genre_names,
        "supported_languages": supported_languages,
        "steamspy_owners_estimate": _parse_owners_midpoint(spy_detail.get("owners"))
        or candidate.get("owners_estimate", 0),
        "steamspy_owners_raw": spy_detail.get("owners"),
        "source_timestamp": source_timestamp,
    }


def _enrich_candidate(
    candidate: dict[str, Any],
    cache: JsonCache,
    cutoff: datetime,
    source_timestamp: str,
) -> tuple[dict[str, Any] | None, str]:
    """Run the full enrichment pipeline for one appid.

    Returns (row_or_none, reason). Reason is "ok" on success, otherwise the
    short skip reason (used by the caller to bucket skip stats).
    """
    appid = candidate["appid"]

    store_detail = _fetch_store_detail(cache, appid)
    ok, reason = _passes_storefront_filter(store_detail, cutoff)
    if not ok:
        return None, reason
    assert store_detail is not None  # narrow for type-checkers

    reviews = _fetch_store_reviews(cache, appid)
    if not reviews:
        return None, "appreviews_miss"

    spy_detail = _fetch_steamspy_detail(cache, appid) or {}
    return (
        _build_row(candidate, spy_detail, store_detail, reviews, source_timestamp),
        "ok",
    )


def collect_steam(
    settings: Settings,
    snapshot_dir: Path,
    candidate_limit: int = PRE_FILTER_CANDIDATE_LIMIT,
    final_top_n: int = FINAL_TOP_N,
) -> Path:
    """Phase 1 entry point. Writes steam.json into snapshot_dir."""
    started = time.time()
    cache = JsonCache(settings.cache_dir, settings.cache_ttl_hours)
    source_timestamp = datetime.now(timezone.utc).isoformat()
    cutoff = datetime.now(timezone.utc) - timedelta(days=RECENT_WINDOW_DAYS)

    pool = _fetch_indie_pool(cache, target_size=candidate_limit)
    if not pool:
        log.error("indie pool empty -- aborting")
        out = snapshot_dir / "steam.json"
        out.write_text("[]", encoding="utf-8")
        return out

    candidates: Iterable[dict[str, Any]] = pool
    log.info(
        "enriching %d candidates -- ~%.1f min at %.1fs each",
        len(pool),
        len(pool) * (STORE_SLEEP * 2 + STEAMSPY_DETAIL_SLEEP) / 60,
        STORE_SLEEP * 2 + STEAMSPY_DETAIL_SLEEP,
    )

    rows: list[dict[str, Any]] = []
    skip_reasons: dict[str, int] = {}
    for idx, candidate in enumerate(candidates, start=1):
        row, reason = _enrich_candidate(candidate, cache, cutoff, source_timestamp)
        if row is None:
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
        else:
            rows.append(row)
        if idx % PROGRESS_EVERY == 0:
            log.info(
                "progress: %d/%d processed, kept=%d skipped=%d cache=%s",
                idx,
                candidate_limit,
                len(rows),
                sum(skip_reasons.values()),
                cache.stats.as_dict(),
            )

    rows.sort(key=lambda r: r["total_reviews"], reverse=True)
    rows = rows[:final_top_n]

    out = snapshot_dir / "steam.json"
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    elapsed = time.time() - started
    log.info(
        "steam.json written: rows=%d skipped=%d skip_reasons=%s cache=%s elapsed=%.1fs path=%s",
        len(rows),
        sum(skip_reasons.values()),
        skip_reasons,
        cache.stats.as_dict(),
        elapsed,
        out,
    )
    return out
