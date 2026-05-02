"""Configuration loader.

Reads .env (if present) and exposes a typed Settings object.
Phase 1 only requires SNAPSHOT_DIR / CACHE_TTL_HOURS / LOG_LEVEL.
Other channel keys are read but only emit warnings if the matching phase
is not requested.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dotenv is in requirements.txt
    def load_dotenv(*_args, **_kwargs):  # type: ignore[no-redef]
        return False


SKILL_ROOT = Path(__file__).resolve().parents[2]
"""Path to .claude/skills/trend-collector/."""


@dataclass(frozen=True)
class Settings:
    """Resolved runtime settings. Frozen so callers can pass it around safely."""

    skill_root: Path
    snapshot_dir: Path
    report_dir: Path
    cache_dir: Path
    cache_ttl_hours: int
    log_level: str

    # Channel keys (Phase 1 doesn't need them but we surface their presence)
    steam_api_key: str = ""
    youtube_api_key: str = ""
    twitch_client_id: str = ""
    twitch_client_secret: str = ""
    reddit_client_id: str = ""
    reddit_client_secret: str = ""
    reddit_user_agent: str = ""

    # Free-form ENV passthrough used by future phases
    extras: dict[str, str] = field(default_factory=dict)


def load_settings(skill_root: Path | None = None) -> Settings:
    """Load .env from the skill root and return a Settings object."""
    root = skill_root or SKILL_ROOT
    env_path = root / ".env"
    if env_path.exists():
        load_dotenv(env_path)

    snapshot_dir = root / os.getenv("SNAPSHOT_DIR", "data/snapshots")
    report_dir = root / os.getenv("REPORT_DIR", "reports")
    cache_dir = root / ".cache"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    return Settings(
        skill_root=root,
        snapshot_dir=snapshot_dir,
        report_dir=report_dir,
        cache_dir=cache_dir,
        cache_ttl_hours=int(os.getenv("CACHE_TTL_HOURS", "24")),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        steam_api_key=os.getenv("STEAM_API_KEY", ""),
        youtube_api_key=os.getenv("YOUTUBE_API_KEY", ""),
        twitch_client_id=os.getenv("TWITCH_CLIENT_ID", ""),
        twitch_client_secret=os.getenv("TWITCH_CLIENT_SECRET", ""),
        reddit_client_id=os.getenv("REDDIT_CLIENT_ID", ""),
        reddit_client_secret=os.getenv("REDDIT_CLIENT_SECRET", ""),
        reddit_user_agent=os.getenv("REDDIT_USER_AGENT", ""),
    )


def configure_logging(level: str, log_file: Path | None = None) -> None:
    """Configure root logger.

    Always emits to stderr; if log_file is given, also writes to that file
    with line-level flushing so a kill -9 won't lose the tail.
    """
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
        # Force flush on every record (Python file handler buffers by default).
        original_emit = file_handler.emit

        def _emit_and_flush(record: logging.LogRecord) -> None:
            original_emit(record)
            file_handler.flush()

        file_handler.emit = _emit_and_flush  # type: ignore[method-assign]
        handlers.append(file_handler)

    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
        force=True,
    )


def warn_missing_keys(settings: Settings, phases: list[int]) -> None:
    """Warn when a phase will run but its API keys are missing.

    Each collector still handles missing keys gracefully (writes []), but a
    leading warning helps surface the wiring issue at the start of the run
    instead of mid-pipeline.
    """
    log = logging.getLogger("trend_collector.config")
    requirements: dict[int, list[tuple[str, str]]] = {
        2: [("YOUTUBE_API_KEY", settings.youtube_api_key)],
        3: [
            ("TWITCH_CLIENT_ID", settings.twitch_client_id),
            ("TWITCH_CLIENT_SECRET", settings.twitch_client_secret),
        ],
        4: [
            ("REDDIT_CLIENT_ID", settings.reddit_client_id),
            ("REDDIT_CLIENT_SECRET", settings.reddit_client_secret),
        ],
    }
    for phase in phases:
        for name, value in requirements.get(phase, []):
            if not value:
                log.warning(
                    "phase %d requested but %s is not set; collector will write empty output",
                    phase,
                    name,
                )
