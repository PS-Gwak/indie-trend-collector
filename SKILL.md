---
name: trend-collector
description: Collect and rank indie game trends across Steam, YouTube, Twitch, Reddit. Market-research tool — produces Korean markdown report covering 1-150 indie game universe with separate Top 5 box, per-genre breakdown (Steam genres + SteamSpy tags), price × genre cross-tab, and per-channel signal columns. Mission is market-scan input for next-game planning, not validation of pre-existing picks.
---

# trend-collector

Indie game trend collector. Aggregates signals from four channels
(Steam · YouTube · Twitch · Reddit) and produces a Korean markdown report
covering the 1–150 indie game universe — overall Top 5 box, per-price-bucket
rankings, per-genre breakdown, and a price-bucket × genre cross-tab.

## When to invoke

- "Pull this week's indie trend report" / "Refresh the trend snapshot"
- Before a regular planning checkpoint that needs current market data
- At the start of a new game planning cycle ("what's working in the market right now?")

## When NOT to invoke

- Deep-dive on a single game (different tool needed)
- Streamer contact harvesting (separate tool, intentionally not in scope here)
- AAA / non-indie analysis

## Required environment variables

Loaded from `.env` (see `.env.example`):

- `YOUTUBE_API_KEY`
- `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`
- `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, `REDDIT_USER_AGENT`

`STEAM_API_KEY` is reserved in `.env.example` but unused — Steam Storefront
and SteamSpy are public endpoints.

## Output

- `data/snapshots/{YYYY-MM-DD}/{channel}.json` — per-channel raw data (git-ignored)
- `data/snapshots/{YYYY-MM-DD}/integrated.json` — joined data (git-ignored)
- `reports/{YYYY-MM-DD}-trend-report.md` — Korean markdown report

## Pipeline (Phase 0–6)

```
Phase 0  Skeleton + auth
Phase 1  Steam universe (indie + 1y + price-bucket labelling)         core
Phase 2  YouTube series signal (channels_total / series / deep_series)
Phase 3  Twitch 5 metrics (live / clips / streamer count / broadcasts / followers)
Phase 4  Reddit mentions (5 subs + posts / comments / upvotes)
Phase 5  Integration + period diff (1y/3m/1m/1w)
Phase 6  Markdown report (Top 5 box, price buckets, genre, price × genre cross-tab)
```

## Key design decisions (summary)

1. 1–150 unified ranking + separate Top 5 box + price × genre cross-tab.
   Genre analysis uses Steam official `genres` (primary) and SteamSpy `tags`
   (supplement, sparse coverage on recent releases).
2. Reddit: five fixed subreddits (r/IndieGaming, r/IndieDev, r/Steam,
   r/pcgaming, r/gaming). Post / comment / upvote counted separately.
   Time windows: 1y / 3m / 1m / 1w.
3. Price buckets (5) + separate FREE bucket + perception-price label column.
4. Steam price uses MSRP.
5. SteamSpy (reference) + review count (primary) cross-checked.
6. YouTube series definition: ≥2 videos = series channel, ≥5 = deep-series.
   Bonus signals: series span (days), views per minute total.
7. Code and code comments in English; report output in Korean.
   `data/snapshots/` git-ignored; `reports/` committed.

## Hypothesis vs data comparison (not a sanity-check assertion)

`assert_top3_present()` locates a small, hardcoded list of "operator's prior
guesses" in the dataset and renders a comparison table — purely informational.
Discrepancy between operator intuition and what the data actually shows is a
learning signal, not a bug. The comparison games can be edited in
`src/trend_collector/report.py` (constant `MEETING_GUESS_TARGETS`).

## Usage

```bash
# Full pipeline (Phase 1–6) with default 600 candidate pool
python -m trend_collector run

# Smaller candidate pool for fast testing
python -m trend_collector run --candidate-limit 100

# Single phase
python -m trend_collector run --phase 1
python -m trend_collector run --phase 2,3

# Re-render report only (no API calls)
python -m trend_collector report --date 2026-05-02
```

## Project context

Built and used by **BACO GAMES**, a small indie game studio in South Korea,
to inform price-tier and genre decisions for upcoming titles. Read-only,
single-machine, non-commercial use. See [README.md](./README.md) for the
full Reddit usage policy and rate-limit posture.
