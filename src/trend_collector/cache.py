"""Simple file-backed JSON cache.

Layout: .cache/{namespace}/{sha1(key)}.json
Each file stores {"stored_at": iso8601, "value": ...}.
TTL is taken from Settings.cache_ttl_hours.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"hits": self.hits, "misses": self.misses}


class JsonCache:
    """Tiny file cache — atomic enough for our single-process collector."""

    def __init__(self, root: Path, ttl_hours: int) -> None:
        self.root = root
        self.ttl_seconds = ttl_hours * 3600
        self.stats = CacheStats()

    def _path(self, namespace: str, key: str) -> Path:
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
        ns_dir = self.root / namespace
        ns_dir.mkdir(parents=True, exist_ok=True)
        return ns_dir / f"{digest}.json"

    def get(self, namespace: str, key: str) -> Any | None:
        path = self._path(namespace, key)
        if not path.exists():
            self.stats.misses += 1
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("cache read failed for %s: %s", path, exc)
            self.stats.misses += 1
            return None

        age = time.time() - payload.get("stored_at_epoch", 0)
        if age > self.ttl_seconds:
            self.stats.misses += 1
            return None

        self.stats.hits += 1
        return payload.get("value")

    def set(self, namespace: str, key: str, value: Any) -> None:
        path = self._path(namespace, key)
        payload = {"stored_at_epoch": time.time(), "value": value}
        try:
            path.write_text(json.dumps(payload), encoding="utf-8")
        except OSError as exc:
            log.warning("cache write failed for %s: %s", path, exc)
