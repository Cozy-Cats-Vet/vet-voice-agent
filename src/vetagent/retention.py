"""Delete old call records (JSON and audio) after the number of days the clinic chooses."""

from __future__ import annotations

import logging
import time
from pathlib import Path

log = logging.getLogger(__name__)

_last_run: dict[Path, float] = {}


def prune(log_dir: Path, days: int, now: float | None = None) -> int:
    """Remove call files older than `days`. 0 keeps everything. Returns how many files were removed."""
    if days <= 0 or not log_dir.is_dir():
        return 0
    cutoff = (now or time.time()) - days * 86400
    removed = 0
    for f in log_dir.iterdir():
        if f.suffix in (".json", ".wav") and f.is_file() and f.stat().st_mtime < cutoff:
            try:
                f.unlink()
                removed += 1
            except OSError as exc:
                log.warning("could not remove old call file %s: %s", f.name, exc)
    if removed:
        log.info("removed %d call file(s) older than %d days", removed, days)
    return removed


def prune_now_and_then(log_dir: Path, days: int, every_s: float = 3600) -> int:
    """prune(), at most once per `every_s` for each folder (called after every call)."""
    t = time.monotonic()
    if t - _last_run.get(log_dir, -every_s) < every_s:
        return 0
    _last_run[log_dir] = t
    return prune(log_dir, days)
