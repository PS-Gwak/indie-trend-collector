# indie-trend-collector

A small market-research script that aggregates publicly available indie-game
trend signals from Steam, YouTube, Twitch, and Reddit, and produces a Korean
markdown report scoped to the top 1–150 indie titles released in the past year.

Built and used by **BACO GAMES**, a two-person indie game studio based in
South Korea, to inform price-tier and genre decisions for upcoming titles.
The tool is read-only, runs on a single developer machine, and is not a
hosted service.

---

## What it does

For each game in a candidate pool of ~150 recent indie Steam releases:

1. **Steam** (Storefront + SteamSpy): pulls release date, indie-genre flag,
   review count, price (MSRP), demo availability, early-access flag, language
   support, official genres, and SteamSpy tags.
2. **YouTube Data API v3**: counts unique channels covering the title and
   classifies them as series channels (≥2 videos) or deep-series channels
   (≥5 videos) — a signal of "is this game watchable enough that creators
   come back to it."
3. **Twitch Helix**: per-game live-viewer averages, clip totals, unique
   streamer counts, broadcast counts.
4. **Reddit (PRAW)**: per-subreddit, per-time-window post counts and a
   log-scaled upvote sum from a fixed set of five subreddits.
5. Joins all four channels on Steam appid, computes a weighted composite
   score, and renders a Korean markdown report including:
   - Overall Top 5 box (with genre and price labels)
   - Per-price-bucket rankings (FREE / 0–2$ / 3–4$ / 5–8$ / 9–12$ / 13$+)
   - **Per-genre breakdown** (Steam official genres + SteamSpy tag supplement)
   - **Price-bucket × genre cross-tab**
   - Early-access vs released split
   - Language-support slice
   - Diff vs the previous snapshot in the same parent directory

---

## Reddit usage (read-only, narrow scope)

The Reddit channel uses PRAW exclusively in read-only mode and is limited to
the operations described below. Source code lives in
`src/trend_collector/channels/reddit.py`.

**Subreddits (hardcoded, will not be expanded without a fresh review):**
- r/IndieGaming
- r/IndieDev
- r/Steam
- r/pcgaming
- r/gaming

**For each game title in the candidate list (~150 titles), per run:**
- Calls `subreddit.search(query=title, time_filter=...)` over four time
  windows: 1 year, 3 months, 1 month, 1 week.
- Reads only four fields from each returned post: `title`, `created_utc`,
  `score`, `num_comments`.
- Computes per-subreddit, per-window aggregates: post count and
  `mention_score = posts + log(upvotes + 1)`.

**Volume:** Well under 1,000 requests per day, run manually or once daily,
within the documented 60 RPM rate limit. Exponential backoff on 429.

**The Reddit channel does NOT:**
- Post, comment, vote, or send any private messages.
- Read or store post bodies, comment trees, author usernames, or any
  user-identifying fields.
- Republish, redistribute, or make Reddit content publicly available.
- Train or fine-tune any machine learning model on Reddit data.
- Cache data beyond a short rolling window needed for the trend computation.

**User-Agent format:**
```
python:indie-trend-collector:v0.1 (by /u/Expensive-File4935)
```

---

## Installation

```bash
git clone https://github.com/PS-Gwak/indie-trend-collector.git
cd indie-trend-collector

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configuration

Copy the example env file and fill in your credentials:

```bash
cp .env.example .env
# then edit .env
```

| Variable | Channel | Notes |
|---|---|---|
| `YOUTUBE_API_KEY` | YouTube | Get from [GCP Console](https://console.cloud.google.com/apis/library/youtube.googleapis.com) |
| `TWITCH_CLIENT_ID` | Twitch | Register an app at [dev.twitch.tv/console](https://dev.twitch.tv/console) |
| `TWITCH_CLIENT_SECRET` | Twitch | Same registration |
| `REDDIT_CLIENT_ID` | Reddit | Script-type app at [reddit.com/prefs/apps](https://www.reddit.com/prefs/apps) (requires Reddit Data API approval) |
| `REDDIT_CLIENT_SECRET` | Reddit | Same registration |
| `REDDIT_USER_AGENT` | Reddit | Format: `python:indie-trend-collector:v0.1 (by /u/<your_username>)` |

Steam Storefront and SteamSpy do not require an API key — they are public
endpoints. The `STEAM_API_KEY` slot in `.env.example` is reserved but
currently unused by the script.

`.env` is git-ignored. Never commit it.

## Usage

```bash
# Health-check all channels
python -m trend_collector ping

# Run the full pipeline (Phase 1–6) with a small candidate pool for testing
python -m trend_collector run --candidate-limit 100

# Default candidate pool (600 — slower, hit Steam Storefront throttle)
python -m trend_collector run

# Re-render the markdown report for an existing snapshot (no API calls)
python -m trend_collector report --date 2026-05-02
```

Outputs:

- `data/snapshots/{YYYY-MM-DD}/{channel}.json` — per-channel raw data (git-ignored)
- `data/snapshots/{YYYY-MM-DD}/integrated.json` — joined data (git-ignored)
- `reports/{YYYY-MM-DD}-trend-report.md` — Korean markdown report

## Project structure

```
.
├── SKILL.md                  # Skill manifest (used by Claude Code)
├── README.md                 # This file
├── LICENSE                   # MIT
├── pyproject.toml
├── requirements.txt
├── .env.example
├── .gitignore
├── src/
│   └── trend_collector/
│       ├── __main__.py       # python -m trend_collector entrypoint
│       ├── cli.py            # Argparse: ping / run / report
│       ├── config.py         # Settings dataclass + .env loader
│       ├── ping.py           # Per-channel health check
│       ├── pricing.py        # MSRP → 6-bucket + perception label
│       ├── integrate.py      # Phase 5: join + composite score + diff
│       ├── report.py         # Phase 6: Korean markdown renderer
│       └── channels/
│           ├── steam.py      # Phase 1
│           ├── youtube.py    # Phase 2
│           ├── twitch.py     # Phase 3
│           └── reddit.py     # Phase 4 (PRAW read-only)
└── scripts/
    └── inspect_steam.py      # Local snapshot inspector
```

## License

MIT — see [LICENSE](./LICENSE).

---

## 한국어 요약

BACO GAMES (한국 2인 인디 게임 스튜디오) 가 다음 게임 기획 시 가격대·장르
의사결정 근거 자료를 만들기 위해 사용하는 시장 조사 스크립트.

스팀·유튜브·트위치·레딧 4채널에서 인디 게임 트렌드 신호를 수집하고, 1~150위
인디 게임 전체의 장르·가격·발매시점 분포를 한국어 마크다운 리포트로
생성합니다. 모든 호출은 read-only이며 단일 개발자 머신에서 실행됩니다.

상세 사용법 / 호출 패턴 / Reddit 정책 준수 사항은 위 영문 섹션 참조.
