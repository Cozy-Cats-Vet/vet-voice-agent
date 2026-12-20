"""Delete old call records after the number of days the clinic chooses (keep_call_records_days).

A call's files share a name stem, `<UTC start, YYYYMMDDTHHMMSS>_<number>_<tag>`: the record (`.json`), its
recording if the phone system's audio was placed beside it (`.wav`, `.mp3`, `.ogg`), and each voice message
(`_msg<N>.wav`). A call's age comes from the start time in its name, so a record that staff edited later (a
correction, a review) still goes on time, together with its audio. Files without that name fall back to their own
modification time. Once a call's files are gone, its read marks in the inbox database are removed too.

The portal runs this once a day at `prune_at` (clinic time, overnight by default); see web.app.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

CALL_SUFFIXES = (".json", ".wav", ".mp3", ".ogg", ".json.tmp")
_STEM = re.compile(r"^(\d{8}T\d{6})_[^.]*?(?:_msg\d{1,3})?(?:\.json\.tmp|\.[a-z0-9]+)$")
_MSG = re.compile(r"_msg\d{1,3}$")

def _is_call_file(f: Path) -> bool:
    return f.name.endswith(CALL_SUFFIXES) and f.is_file()


def call_stem(name: str) -> str:
    """The call a file belongs to: its name without extension and without a _msgN suffix."""
    base = name[: -len(".json.tmp")] if name.endswith(".json.tmp") else name.rsplit(".", 1)[0]
    return _MSG.sub("", base)


def _started(f: Path) -> float:
    """When the call started (from the file name), or the file's modification time for other names."""
    m = _STEM.match(f.name)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
    return f.stat().st_mtime


def prune(log_dir: Path, days: int, now: float | None = None, inbox_db: Path | None = None) -> int:
    """Remove call files older than `days`, and the inbox read marks of calls that no longer exist.

    0 keeps everything. Returns how many files were removed."""
    if days <= 0 or not log_dir.is_dir():
        return 0
    cutoff = (now or time.time()) - days * 86400
    removed = 0
    for f in sorted(log_dir.iterdir()):
        try:
            if not _is_call_file(f) or _started(f) >= cutoff:
                continue
            f.unlink()
            removed += 1
        except OSError as exc:
            log.warning("could not remove old call file %s: %s", f.name, exc)
    if removed:
        log.info("removed %d call file(s) older than %d days", removed, days)
    if inbox_db is not None:
        forget_read_marks(log_dir, Path(inbox_db))
    return removed


def forget_read_marks(log_dir: Path, inbox_db: Path) -> int:
    """Drop read marks for inbox items whose call record is gone. Returns how many were dropped."""
    if not inbox_db.is_file():
        return 0
    calls = {f.name[:-5] for f in log_dir.glob("*.json")}
    try:
        with closing(sqlite3.connect(inbox_db)) as con, con:
            con.execute("PRAGMA secure_delete=ON")
            ids = [r[0] for r in con.execute("SELECT item_id FROM read_state")]
            gone = [(i,) for i in ids if i.rsplit("-", 1)[0] not in calls]
            con.executemany("DELETE FROM read_state WHERE item_id = ?", gone)
    except sqlite3.Error as exc:
        log.warning("could not tidy the inbox read marks in %s: %s", inbox_db, exc)
        return 0
    if gone:
        log.info("removed %d inbox read mark(s) for deleted calls", len(gone))
    return len(gone)


def parse_hhmm(value: str) -> dtime:
    """ "03:00" -> 03:00. Raises ValueError for anything else."""
    h, m = value.strip().split(":")
    return dtime(int(h), int(m))


def seconds_until(at: dtime, now: datetime) -> float:
    """Seconds from `now` (aware, clinic time) to the next `at` on the clock; a full day if it is `at` right now."""
    nxt = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    # Wall-clock arithmetic in the clinic's zone, so a daylight-saving change doesn't shift the run by an hour
    return (nxt.astimezone(timezone.utc) - now.astimezone(timezone.utc)).total_seconds()
