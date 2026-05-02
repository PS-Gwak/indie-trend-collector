"""Quick inspection helper for the latest Phase 1 steam.json.

Usage:
    python scripts/inspect_steam.py [<YYYY-MM-DD>]

Prints:
    - row count + skip totals
    - top-N by total_reviews
    - price-bucket distribution
    - validation targets (Slay the Spire 2 / Megabonk / Vampire Crawlers)
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from pathlib import Path

VALIDATION_TARGETS = {
    2868840: "Slay the Spire 2",
    3405340: "Megabonk",
    3265700: "Vampire Crawlers",
}

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_ROOT = ROOT / "data" / "snapshots"


def latest_snapshot() -> Path:
    if not SNAPSHOT_ROOT.exists():
        raise SystemExit(f"snapshot dir not found: {SNAPSHOT_ROOT}")
    dates = sorted(p.name for p in SNAPSHOT_ROOT.iterdir() if p.is_dir())
    if not dates:
        raise SystemExit("no snapshot dirs")
    return SNAPSHOT_ROOT / dates[-1]


def main() -> None:
    if len(sys.argv) > 1:
        snap = SNAPSHOT_ROOT / sys.argv[1]
    else:
        snap = latest_snapshot()
    f = snap / "steam.json"
    if not f.exists():
        raise SystemExit(f"missing {f}")
    rows = json.loads(f.read_text())
    print(f"snapshot: {snap}")
    print(f"rows: {len(rows)}")
    if not rows:
        return

    print("\n=== top 15 by total_reviews ===")
    for r in rows[:15]:
        print(
            f"  {r['appid']:>8} | {r['total_reviews']:>7,} reviews "
            f"| {r['price_bucket']:<6} | {r['release_date']:<14} | {r['name'][:50]}"
        )

    print("\n=== price bucket distribution ===")
    buckets = Counter(r["price_bucket"] for r in rows)
    for b in ["FREE", "0~2$", "3~4$", "5~8$", "9~12$", "13$+"]:
        print(f"  {b:<6} {buckets.get(b, 0):>4}")

    print("\n=== early access vs released ===")
    ea = sum(1 for r in rows if r["is_early_access"])
    print(f"  early_access: {ea}, released: {len(rows) - ea}")

    print("\n=== demo availability ===")
    demo = sum(1 for r in rows if r["has_demo"])
    print(f"  has_demo: {demo}/{len(rows)}")

    print("\n=== validation targets ===")
    by_appid = {r["appid"]: (idx, r) for idx, r in enumerate(rows, start=1)}
    for appid, label in VALIDATION_TARGETS.items():
        if appid in by_appid:
            rank, r = by_appid[appid]
            print(
                f"  HIT  {label:<20} (appid={appid}) -> rank #{rank}, "
                f"{r['total_reviews']:,} reviews, {r['price_bucket']}"
            )
        else:
            print(f"  MISS {label:<20} (appid={appid}) NOT in result")


if __name__ == "__main__":
    main()
