"""argparse-based CLI: ping / run --phase / report --date.

Phase 1 wires Steam.
Phase 2 wires YouTube. Phase 3 wires Twitch. Phase 4 wires Reddit.
Phase 5 wires the integrate step. Phase 6 wires the markdown report.
Default `run` (no --phase) executes all phases 1..6 in order.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

from trend_collector.channels.steam import collect_steam
from trend_collector.channels.youtube import collect_youtube
from trend_collector.channels.twitch import collect_twitch
from trend_collector.channels.reddit import collect_reddit
from trend_collector.config import (
    SKILL_ROOT,
    Settings,
    configure_logging,
    load_settings,
    warn_missing_keys,
)
from trend_collector.integrate import integrate
from trend_collector.ping import run_ping
from trend_collector.report import render_report

log = logging.getLogger(__name__)


ALL_PHASES = [1, 2, 3, 4, 5, 6]


def _parse_phases(arg: str | None) -> list[int]:
    """`--phase 1` -> [1], `--phase 1,2` -> [1, 2]. Default: all phases 1..6."""
    if not arg:
        return list(ALL_PHASES)
    out: list[int] = []
    for token in arg.split(","):
        token = token.strip()
        if not token:
            continue
        out.append(int(token))
    return out


def _today_dir(snapshot_dir: Path) -> Path:
    today = datetime.now().strftime("%Y-%m-%d")
    target = snapshot_dir / today
    target.mkdir(parents=True, exist_ok=True)
    return target


def _load_game_names(snapshot_dir: Path) -> list[str]:
    """Read game names from snapshot_dir/steam.json (empty list if missing)."""
    steam_path = snapshot_dir / "steam.json"
    if not steam_path.exists():
        log.warning("game names: steam.json missing at %s", steam_path)
        return []
    try:
        rows = json.loads(steam_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("game names: failed to read steam.json: %s", exc)
        return []
    return [r["name"] for r in rows if isinstance(r, dict) and r.get("name")]


def _cmd_ping(args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    return run_ping(settings)


def _run_phase(
    phase: int,
    settings: Settings,
    snapshot_dir: Path,
    candidate_limit: int | None,
) -> None:
    """Dispatch one phase. Failures bubble up so `run` aborts on the bad phase."""
    if phase == 1:
        kwargs: dict[str, int] = {}
        if candidate_limit:
            kwargs["candidate_limit"] = int(candidate_limit)
        collect_steam(settings, snapshot_dir, **kwargs)
    elif phase == 2:
        collect_youtube(settings, snapshot_dir, _load_game_names(snapshot_dir))
    elif phase == 3:
        collect_twitch(settings, snapshot_dir, _load_game_names(snapshot_dir))
    elif phase == 4:
        collect_reddit(settings, snapshot_dir, _load_game_names(snapshot_dir))
    elif phase == 5:
        integrate(settings, snapshot_dir)
    elif phase == 6:
        render_report(settings, snapshot_dir)
    else:
        log.warning("unknown phase %d -- skipping", phase)


def _cmd_run(args: argparse.Namespace) -> int:
    settings = load_settings()
    log_file = settings.skill_root / "run.log"
    configure_logging(settings.log_level, log_file=log_file)
    phases = _parse_phases(args.phase)
    warn_missing_keys(settings, phases)

    snapshot_dir = _today_dir(settings.snapshot_dir)
    log.info("snapshot dir: %s phases=%s log_file=%s", snapshot_dir, phases, log_file)

    candidate_limit_arg = getattr(args, "candidate_limit", None)
    for phase in phases:
        log.info("=== phase %d start ===", phase)
        _run_phase(phase, settings, snapshot_dir, candidate_limit_arg)
        log.info("=== phase %d done ===", phase)
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    date = args.date
    if not date:
        date = datetime.now().strftime("%Y-%m-%d")
    snapshot_dir = settings.snapshot_dir / date
    if not snapshot_dir.exists():
        log.error("snapshot dir not found: %s", snapshot_dir)
        return 2
    out = render_report(settings, snapshot_dir)
    print(f"report written: {out}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trend_collector",
        description="Indie game trend collector (Steam/YouTube/Twitch/Reddit).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("ping", help="Health-check each channel.").set_defaults(
        func=_cmd_ping
    )

    run = sub.add_parser("run", help="Run collection phases.")
    run.add_argument(
        "--phase",
        help="Comma-separated phase numbers (default: 1,2,3,4,5,6).",
        default=None,
    )
    run.add_argument(
        "--candidate-limit",
        type=int,
        help="Override Phase 1 Storefront candidate pool size (default: 600).",
    )
    run.set_defaults(func=_cmd_run)

    report = sub.add_parser("report", help="Render markdown report (Phase 6).")
    report.add_argument("--date", help="YYYY-MM-DD snapshot to render.")
    report.set_defaults(func=_cmd_report)

    return parser


def main(argv: list[str] | None = None) -> int:
    # Ensure the package import path includes our src/ when invoked via -m
    sys.path.insert(0, str((SKILL_ROOT / "src").resolve()))
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
