"""Phase 6: Korean markdown trend report generator.

Reads integrated.json (or falls back to steam.json with composite=total_reviews)
and renders a single markdown file with:

    1. Mission line + data sources + generation timestamp
    2. Top 5 box (overall composite ranking, with genre + price labels)
    3. Meeting-guess vs data comparison (former validation assertion, demoted)
    4. Per-price-bucket rankings (FREE / 0~2$ / 3~4$ / 5~8$ / 9~12$ / 13$+)
    5. Per-genre breakdown (Steam official genres + SteamSpy tag supplement)
    6. Price-bucket × genre cross-tab
    7. Early-access vs released split
    8. Language slice (top-5 languages by game count)
    9. Trend deltas (rising / steady / new) from previous snapshot diff
    10. Appendix: per-channel raw column glossary
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from trend_collector.config import Settings

log = logging.getLogger(__name__)


# Operator hypothesis targets — used for the hypothesis-vs-data comparison
# table only, not as a sanity-check assertion. Edit this constant to reflect
# your own prior guesses about the top indie titles in the current period.
MEETING_GUESS_TARGETS: list[dict[str, Any]] = [
    {"appid": 2868840, "name": "Slay the Spire 2", "label": "Slay the Spire 2", "guess_rank": 1},
    {"appid": 3405340, "name": "Megabonk", "label": "Megabonk (alias unverified)", "guess_rank": 2},
    {"appid": 3265700, "name": "Vampire Crawlers", "label": "Vampire Crawlers", "guess_rank": 3},
]

# Backward-compat alias so callers using the old name still work.
VALIDATION_TARGETS = MEETING_GUESS_TARGETS

PRICE_BUCKETS_ORDERED = ["FREE", "0~2$", "3~4$", "5~8$", "9~12$", "13$+"]

# Genres that are not actually game-design genres but Steam categorisation
# noise — exclude from the genre-breakdown ranking (still shown if asked).
GENRE_NOISE = {"Indie", "Early Access", "Free To Play", "Free to Play"}

# Top-N for the overall Top-5 box at the start of the report.
TOP_N_OVERALL = 5

# Maximum row count to render per price-bucket table.
MAX_ROWS_PER_BUCKET = 150

# Maximum row count to render per early-access track / language slice.
MAX_ROWS_PER_TRACK = 50


# ---------------------------------------------------------------------------
# Validation assertions
# ---------------------------------------------------------------------------

def assert_top3_present(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Locate the 3 meeting-guess games in the integrated dataset.

    Despite the legacy name, this is no longer a sanity-check assertion —
    the result feeds the "meeting guess vs data" comparison section.

    Returns:
        {
          "present": [{"name": str, "appid": int, "rank": int}, ...],
          "missing": [{"name": str, "appid": int}, ...],
        }
    """
    by_appid: dict[int, tuple[int, dict[str, Any]]] = {}
    for idx, row in enumerate(rows, start=1):
        appid_raw = row.get("appid")
        if isinstance(appid_raw, int):
            by_appid[appid_raw] = (idx, row)

    present: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for target in MEETING_GUESS_TARGETS:
        appid = int(target["appid"])
        if appid in by_appid:
            rank, row = by_appid[appid]
            present.append(
                {
                    "name": row.get("name") or target["name"],
                    "appid": appid,
                    "rank": rank,
                }
            )
        else:
            missing.append({"name": target["name"], "appid": appid})
    return {"present": present, "missing": missing}


# ---------------------------------------------------------------------------
# Markdown rendering helpers
# ---------------------------------------------------------------------------

def _md_escape(text: str) -> str:
    """Escape pipe + newline for safe markdown table cells."""
    if text is None:
        return ""
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def _fmt_int(value: Any) -> str:
    if value is None:
        return "-"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


def _fmt_float(value: Any, digits: int = 4) -> str:
    if value is None:
        return "-"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def _fmt_bool(value: Any) -> str:
    if value is None:
        return "-"
    return "O" if bool(value) else "X"


def _yesno_kr(value: Any) -> str:
    if value is None:
        return "-"
    return "예" if bool(value) else "아니오"


# ---------------------------------------------------------------------------
# Language tokenisation
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")


def _split_languages(raw: str | None) -> list[str]:
    """Tokenise Storefront's supported_languages HTML blob into clean names."""
    if not raw:
        return []
    cleaned = _TAG_RE.sub("", raw)
    cleaned = cleaned.split("languages with full audio support")[0]
    cleaned = cleaned.replace("*", "").replace(" ,", ",")
    parts = [p.strip() for p in cleaned.split(",")]
    return [p for p in parts if p]


# ---------------------------------------------------------------------------
# Section renderers
# ---------------------------------------------------------------------------

def _render_header(rows: list[dict[str, Any]], snapshot_date: str, source_label: str) -> str:
    generated = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    lines = [
        f"# {snapshot_date} 인디 게임 트렌드 리포트",
        "",
        "## 📊 미션 한 줄",
        "",
        "> 1~150위 인디 게임 전체의 장르·가격·발매시점 트래픽·트렌드 파악. "
        "1~5위는 별도 박스로 표기, 6~150위까지 전부 데이터 분석. "
        "장르 순위 + 가격 순위 분포로 다음 게임 기획 시장 조사 input 확보.",
        "",
        f"- **데이터 출처**: `{source_label}` ({len(rows)} rows)",
        f"- **스냅샷 날짜**: {snapshot_date}",
        f"- **리포트 생성 시각**: {generated}",
        "- **위치**: 시장 조사 단계. "
        "1~5위 사전 가설은 §사전 가설 vs 데이터 비교 표 참조.",
        "",
    ]
    return "\n".join(lines)


def _render_top5_section(rows: list[dict[str, Any]]) -> str:
    """Overall composite Top-N box, with genre + price labels for context."""
    top = rows[:TOP_N_OVERALL]
    lines = [
        f"## 🥇 통합 Top {TOP_N_OVERALL} (composite_score desc)",
        "",
        "전체 1~150위에서 composite_score 상위 N개. 장르·가격대 라벨 동반.",
        "",
        "| rank | 게임명 | 장르 (Steam) | 가격대 | 리뷰 수 | composite | 출시일 |",
        "|---:|---|---|---|---:|---:|---|",
    ]
    for rank, row in enumerate(top, start=1):
        genres = row.get("genres") or []
        genre_str = ", ".join(g for g in genres if g not in GENRE_NOISE) or "-"
        lines.append(
            f"| {rank} "
            f"| {_md_escape(row.get('name') or '')} "
            f"| {_md_escape(genre_str)} "
            f"| {_md_escape(row.get('price_bucket') or '-')} "
            f"| {_fmt_int(row.get('total_reviews'))} "
            f"| {_fmt_float(row.get('composite_score'), 4)} "
            f"| {_md_escape(row.get('release_date') or '')} |"
        )
    lines.append("")
    return "\n".join(lines)


def _render_comparison_section(rows: list[dict[str, Any]]) -> str:
    """Meeting-guess vs data comparison (former validation assertion)."""
    summary = assert_top3_present(rows)
    lines = [
        "## 🔁 사전 가설 vs 데이터 비교",
        "",
        "운영자가 사전에 직관으로 추측한 Top 3가 데이터에서 어떤 순위로 나왔는지 단순 비교. "
        "**이는 검증 어설션이 아님** — 직관과 데이터의 이격 자체가 학습 신호. "
        "일치 의무 없음.",
        "",
        "| 사전 가설 순위 | 게임 | appid | 데이터 결과 | 이격 |",
        "|---:|---|---|---|---|",
    ]
    by_appid = {int(p["appid"]): p for p in summary["present"]}
    for target in MEETING_GUESS_TARGETS:
        appid = int(target["appid"])
        label = target["label"]
        guess_rank = target["guess_rank"]
        if appid in by_appid:
            data_rank = by_appid[appid]["rank"]
            gap = data_rank - guess_rank
            gap_str = f"+{gap}" if gap > 0 else (str(gap) if gap < 0 else "0")
            lines.append(
                f"| 추측 #{guess_rank} | {_md_escape(label)} | {appid} "
                f"| 데이터 #{data_rank} | {gap_str} |"
            )
        else:
            lines.append(
                f"| 추측 #{guess_rank} | {_md_escape(label)} | {appid} "
                f"| 미발견 (100후보 풀 한계 또는 영어명 미확정) | — |"
            )
    lines.extend([
        "",
        f"- present={len(summary['present'])}, missing={len(summary['missing'])} "
        "(missing = 데이터셋에 없음, 600 후보 풀 실행 또는 게임명 재확인 필요)",
        "",
    ])
    return "\n".join(lines)


def _bucket_table_header() -> list[str]:
    return [
        "| rank | 게임명 | 리뷰 수 | composite | 출시일 | 데모 | 얼리액세스 |",
        "|---:|---|---:|---:|---|:---:|:---:|",
    ]


def _bucket_table_row(rank: int, row: dict[str, Any]) -> str:
    return (
        f"| {rank} "
        f"| {_md_escape(row.get('name') or '')} "
        f"| {_fmt_int(row.get('total_reviews'))} "
        f"| {_fmt_float(row.get('composite_score'), 4)} "
        f"| {_md_escape(row.get('release_date') or '')} "
        f"| {_fmt_bool(row.get('has_demo'))} "
        f"| {_fmt_bool(row.get('is_early_access'))} |"
    )


def _render_price_bucket_section(rows: list[dict[str, Any]]) -> str:
    lines = [
        "## 💰 가격대별 랭킹 (1~150위)",
        "",
        "각 버킷 안에서 composite_score desc. 컬럼: rank / 게임명 / 리뷰수 / composite_score / 출시일 / 데모 / 얼리액세스.",
        "",
    ]
    by_bucket: dict[str, list[dict[str, Any]]] = {b: [] for b in PRICE_BUCKETS_ORDERED}
    for row in rows:
        # Default an unknown bucket to FREE so a future schema break shows up
        # at the top of the report instead of getting silently bucketed into
        # the most expensive premium tier.
        bucket = row.get("price_bucket") or "FREE"
        by_bucket.setdefault(bucket, []).append(row)

    for bucket in PRICE_BUCKETS_ORDERED:
        bucket_rows = by_bucket.get(bucket, [])
        lines.append(f"### {bucket} ({len(bucket_rows)}개)")
        lines.append("")
        if not bucket_rows:
            lines.append("> 해당 버킷에 게임이 없습니다.")
            lines.append("")
            continue
        lines.extend(_bucket_table_header())
        for rank, row in enumerate(bucket_rows[:MAX_ROWS_PER_BUCKET], start=1):
            lines.append(_bucket_table_row(rank, row))
        lines.append("")
    return "\n".join(lines)


def _render_genre_section(rows: list[dict[str, Any]]) -> str:
    """Per-genre breakdown using Steam official genres (primary) + SteamSpy tags (supplement)."""
    # Primary: Steam official genres (100% coverage)
    by_genre: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        for g in (row.get("genres") or []):
            if g in GENRE_NOISE:
                continue
            by_genre.setdefault(g, []).append(row)

    # Sort genres by game count desc.
    genre_ranked = sorted(by_genre.items(), key=lambda kv: -len(kv[1]))

    lines = [
        "## 🎭 장르 분석 (Steam 공식 장르 기준)",
        "",
        "각 게임의 Steam `genres` 필드 기준 (한 게임이 여러 장르에 중복 카운트). "
        "`Indie` / `Early Access` / `Free To Play`는 장르가 아닌 카테고리라 제외.",
        "",
        "| 장르 | 게임 수 | 평균 가격 ($) | 평균 리뷰 수 | 평균 composite |",
        "|---|---:|---:|---:|---:|",
    ]
    for genre, games in genre_ranked:
        prices = [float(g.get("price_usd")) for g in games if isinstance(g.get("price_usd"), (int, float))]
        reviews = [int(g.get("total_reviews") or 0) for g in games]
        composites = [float(g.get("composite_score") or 0) for g in games]
        avg_price = sum(prices) / len(prices) if prices else 0.0
        avg_reviews = sum(reviews) / len(reviews) if reviews else 0.0
        avg_comp = sum(composites) / len(composites) if composites else 0.0
        lines.append(
            f"| {_md_escape(genre)} | {len(games)} "
            f"| {avg_price:.2f} | {avg_reviews:,.0f} | {avg_comp:.4f} |"
        )
    if not genre_ranked:
        lines.append("| (장르 데이터 없음) | - | - | - | - |")
    lines.append("")

    # Supplement: SteamSpy tags (sparse coverage, only for games SteamSpy
    # has indexed — typically older or higher-traffic games).
    by_tag: dict[str, int] = {}
    games_with_tags = 0
    for row in rows:
        tags = row.get("tags") or []
        if tags:
            games_with_tags += 1
        for t in tags:
            by_tag[t] = by_tag.get(t, 0) + 1
    tag_ranked = sorted(by_tag.items(), key=lambda kv: -kv[1])[:15]

    coverage_pct = (games_with_tags * 100 // len(rows)) if rows else 0
    lines.extend([
        "### SteamSpy 태그 보조 분석 (서브 신호)",
        "",
        f"- SteamSpy 태그가 채워진 게임: **{games_with_tags}/{len(rows)} ({coverage_pct}%)**. "
        "SteamSpy는 신생 게임 데이터 반영이 늦어 1년 내 출시작 위주 데이터셋에서 커버리지가 낮음. 참고용.",
        "",
    ])
    if tag_ranked:
        lines.extend([
            "| 태그 | 등장 게임 수 |",
            "|---|---:|",
        ])
        for tag, count in tag_ranked:
            lines.append(f"| {_md_escape(tag)} | {count} |")
    else:
        lines.append("> SteamSpy 태그 데이터 없음.")
    lines.append("")
    return "\n".join(lines)


def _render_price_genre_crosstab(rows: list[dict[str, Any]]) -> str:
    """Price-bucket × genre cross-tab (game count per cell)."""
    # Build cross-tab counts
    crosstab: dict[str, dict[str, int]] = {b: {} for b in PRICE_BUCKETS_ORDERED}
    genre_totals: dict[str, int] = {}
    for row in rows:
        bucket = row.get("price_bucket") or "FREE"
        for g in (row.get("genres") or []):
            if g in GENRE_NOISE:
                continue
            crosstab.setdefault(bucket, {}).setdefault(g, 0)
            crosstab[bucket][g] += 1
            genre_totals[g] = genre_totals.get(g, 0) + 1

    # Top genres by total count, descending.
    top_genres = sorted(genre_totals.items(), key=lambda kv: -kv[1])
    genre_cols = [g for g, _ in top_genres]

    lines = [
        "## 🧮 가격대 × 장르 cross-tab",
        "",
        "셀 = 그 가격대에 속한 그 장르 게임 수. 빈 셀은 0. "
        "장르 열은 전체 등장 빈도 desc.",
        "",
    ]
    if not genre_cols:
        lines.append("> 장르 데이터가 없습니다.")
        lines.append("")
        return "\n".join(lines)

    # Header row
    header_genres = " | ".join(_md_escape(g) for g in genre_cols)
    sep_genres = " | ".join("---:" for _ in genre_cols)
    lines.append(f"| 가격대 | {header_genres} | 행 합계 |")
    lines.append(f"|---| {sep_genres} |---:|")

    for bucket in PRICE_BUCKETS_ORDERED:
        row_counts = crosstab.get(bucket, {})
        cells = " | ".join(str(row_counts.get(g, 0)) for g in genre_cols)
        row_total = sum(row_counts.get(g, 0) for g in genre_cols)
        lines.append(f"| **{bucket}** | {cells} | {row_total} |")

    # Column totals
    col_totals = " | ".join(str(genre_totals[g]) for g in genre_cols)
    grand_total = sum(genre_totals.values())
    lines.append(f"| **열 합계** | {col_totals} | {grand_total} |")
    lines.append("")
    lines.append(
        "> 행 합계 = 그 가격대의 (장르-게임) 페어 수 (한 게임이 N개 장르면 N번 카운트). "
        "열 합계 = 그 장르의 총 등장 횟수."
    )
    lines.append("")
    return "\n".join(lines)


def _render_early_access_section(rows: list[dict[str, Any]]) -> str:
    early = [r for r in rows if r.get("is_early_access")]
    released = [r for r in rows if not r.get("is_early_access")]
    lines = [
        "## 🚀 얼리액세스 vs 정식 분리 트랙",
        "",
        f"- 얼리액세스: {len(early)}개",
        f"- 정식 출시: {len(released)}개",
        "",
        "### 얼리액세스 트랙 (composite desc, 상위 50)",
        "",
    ]
    if early:
        lines.extend(_bucket_table_header())
        for rank, row in enumerate(early[:MAX_ROWS_PER_TRACK], start=1):
            lines.append(_bucket_table_row(rank, row))
    else:
        lines.append("> 얼리액세스 게임이 없습니다.")
    lines.extend(["", "### 정식 출시 트랙 (composite desc, 상위 50)", ""])
    if released:
        lines.extend(_bucket_table_header())
        for rank, row in enumerate(released[:MAX_ROWS_PER_TRACK], start=1):
            lines.append(_bucket_table_row(rank, row))
    else:
        lines.append("> 정식 출시 게임이 없습니다.")
    lines.append("")
    return "\n".join(lines)


def _render_language_section(rows: list[dict[str, Any]]) -> str:
    lang_counts: dict[str, int] = {}
    for row in rows:
        for lang in _split_languages(row.get("supported_languages")):
            lang_counts[lang] = lang_counts.get(lang, 0) + 1
    top_langs = sorted(lang_counts.items(), key=lambda kv: kv[1], reverse=True)[:5]

    lines = [
        "## 🌐 언어 슬라이스 (Top 5 지원 언어)",
        "",
        "supported_languages 토큰화 → 언어별 게임 수.",
        "",
        "| 언어 | 지원 게임 수 |",
        "|---|---:|",
    ]
    for lang, count in top_langs:
        lines.append(f"| {_md_escape(lang)} | {count} |")
    if not top_langs:
        lines.append("| (데이터 없음) | - |")
    lines.append("")
    return "\n".join(lines)


def _render_delta_section(rows: list[dict[str, Any]]) -> str:
    lines = [
        "## 📈 급상승 / 꾸준 / 신규",
        "",
    ]
    has_any_delta = any(
        r.get("delta_total_reviews") is not None
        or r.get("delta_composite_score") is not None
        for r in rows
    )
    if not has_any_delta:
        lines.extend(
            [
                "> 이번이 첫 스냅샷이라 다음 스냅샷부터 비교가 가능합니다.",
                "> (`integrate` 단계가 동일 부모 디렉토리 안의 더 이전 날짜 스냅샷과 diff합니다.)",
                "",
            ]
        )
        return "\n".join(lines)

    rising = sorted(
        [r for r in rows if isinstance(r.get("delta_composite_score"), (int, float))],
        key=lambda r: r["delta_composite_score"] or 0.0,
        reverse=True,
    )
    new_games = [r for r in rows if r.get("delta_composite_score") is None]

    lines.extend(
        [
            "### 급상승 Top 20 (composite delta desc)",
            "",
        ]
    )
    if rising:
        lines.extend(
            [
                "| 게임명 | composite | Δcomposite | Δreviews |",
                "|---|---:|---:|---:|",
            ]
        )
        for row in rising[:20]:
            lines.append(
                f"| {_md_escape(row.get('name') or '')} "
                f"| {_fmt_float(row.get('composite_score'), 4)} "
                f"| {_fmt_float(row.get('delta_composite_score'), 4)} "
                f"| {_fmt_int(row.get('delta_total_reviews'))} |"
            )
    else:
        lines.append("> 비교 가능한 row 없음.")

    lines.extend(["", f"### 신규 등장 ({len(new_games)}개)", ""])
    if new_games:
        lines.extend(
            [
                "| 게임명 | 리뷰 수 | composite |",
                "|---|---:|---:|",
            ]
        )
        for row in new_games[:20]:
            lines.append(
                f"| {_md_escape(row.get('name') or '')} "
                f"| {_fmt_int(row.get('total_reviews'))} "
                f"| {_fmt_float(row.get('composite_score'), 4)} |"
            )
    else:
        lines.append("> 신규 등장 없음.")
    lines.append("")
    return "\n".join(lines)


def _render_appendix() -> str:
    lines = [
        "## 🛠️ 부록 — 채널별 raw 컬럼 설명",
        "",
        "### Steam (Phase 1)",
        "- `total_reviews` / `positive_review_pct`: Storefront `appreviews` 요약.",
        "- `price_usd` / `price_bucket` / `price_perception`: 정가(MSRP), 6버킷, 인지가격 라벨.",
        "- `has_demo`: Storefront `data.demos[]` 비어있지 않으면 true.",
        "- `is_early_access`: 장르에 'Early Access' 포함 여부.",
        "- `tags`: SteamSpy `appdetails` tags 상위 5개.",
        "- `steamspy_owners_estimate`: SteamSpy owners 범위 중앙값 (참조용).",
        "",
        "### YouTube (Phase 2)",
        "- `channels_total`: 게임을 다룬 고유 채널 수.",
        "- `channels_series`: 2편 이상 올린 채널 수 (시리즈 채널).",
        "- `channels_deep_series`: 5편 이상 올린 채널 수 (딥 시리즈).",
        "- `series_depth_avg`: 시리즈 채널들의 평균 영상 수.",
        "- `series_ratio`: channels_series / channels_total.",
        "- `youtube_score`: ENV 가중치 적용된 정규화 점수 [0,1].",
        "",
        "### Twitch (Phase 3)",
        "- `avg_live_viewers`: 라이브 평균 동접자.",
        "- `total_clip_views`: 클립 누적 시청 수.",
        "- `unique_streamers`: 라이브 방송한 고유 스트리머 수.",
        "- `broadcast_count`: 방송 수.",
        "- `follower_total_avg`: 스트리머 평균 팔로워. **현재 null** — Twitch가 `/channels/followers`에 user OAuth(`moderator:read:followers`) 토큰을 요구하기 시작(2023). app token만 있는 현재 환경에서는 측정 불가, broadcaster user token 발급 후 활성화 예정.",
        "- `twitch_score`: 위 5개 지표 정규화 점수.",
        "",
        "### Reddit (Phase 4)",
        "- `reddit_by_window`: 1y/3m/1m/1w 윈도우별 sub별 게시글·댓글·업보트.",
        "- `reddit_score`: 1m mention_score 풀 정규화 [0,1].",
        "- `mention_score = posts + log(upvotes+1)`.",
        "",
        "### 통합 (Phase 5)",
        "- `composite_score = WEIGHT_STEAM*norm(reviews) + WEIGHT_YT*yt + WEIGHT_TW*tw + WEIGHT_RD*rd`.",
        "- 가중치 기본값 (`.env.example`): Steam 0.35 / YT 0.30 / TW 0.20 / RD 0.15.",
        "- `delta_total_reviews` / `delta_composite_score`: 같은 부모 디렉토리의 더 이전 스냅샷 대비 변화량 (없으면 null).",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def render_report(settings: Settings, snapshot_dir: Path) -> Path:
    """Render the Korean markdown trend report for a given snapshot directory.

    Falls back to steam.json if integrated.json is missing (composite_score is
    then set equal to total_reviews so per-bucket sorting still works).
    """
    snapshot_date = snapshot_dir.name
    integrated_path = snapshot_dir / "integrated.json"
    steam_path = snapshot_dir / "steam.json"

    if integrated_path.exists():
        rows_raw = json.loads(integrated_path.read_text(encoding="utf-8"))
        source_label = f"data/snapshots/{snapshot_date}/integrated.json"
    elif steam_path.exists():
        rows_raw = json.loads(steam_path.read_text(encoding="utf-8"))
        # Normalize total_reviews into the same [0, 1] range that integrate.py
        # would produce, so the same _fmt_float(score, 4) renders cleanly
        # instead of "156355.0000". Top reviewer count -> 1.0.
        max_reviews = max(
            (int(r.get("total_reviews") or 0) for r in rows_raw if isinstance(r, dict)),
            default=0,
        )
        for r in rows_raw:
            if isinstance(r, dict):
                reviews = int(r.get("total_reviews") or 0)
                norm = (reviews / max_reviews) if max_reviews > 0 else 0.0
                r.setdefault("composite_score", round(norm, 6))
                r.setdefault("youtube_score", 0.0)
                r.setdefault("twitch_score", 0.0)
                r.setdefault("reddit_score", 0.0)
                r.setdefault("delta_total_reviews", None)
                r.setdefault("delta_composite_score", None)
        rows_raw.sort(key=lambda r: r.get("composite_score") or 0.0, reverse=True)
        source_label = f"data/snapshots/{snapshot_date}/steam.json (fallback)"
    else:
        raise FileNotFoundError(
            f"neither integrated.json nor steam.json found under {snapshot_dir}"
        )

    rows = [r for r in rows_raw if isinstance(r, dict)]

    sections = [
        _render_header(rows, snapshot_date, source_label),
        _render_top5_section(rows),
        _render_comparison_section(rows),
        _render_price_bucket_section(rows),
        _render_genre_section(rows),
        _render_price_genre_crosstab(rows),
        _render_early_access_section(rows),
        _render_language_section(rows),
        _render_delta_section(rows),
        _render_appendix(),
    ]
    body = "\n".join(sections)

    settings.report_dir.mkdir(parents=True, exist_ok=True)
    out = settings.report_dir / f"{snapshot_date}-trend-report.md"
    out.write_text(body, encoding="utf-8")
    log.info("report: rendered %s (rows=%d)", out, len(rows))
    return out
