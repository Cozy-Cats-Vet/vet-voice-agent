"""Find finished recordings on the NAS.

Ported from call-log's ingest/watcher.py. The UCM writes a recording while the call is still going, so a
file only counts as finished once its size has stayed the same for `stable_scans` scans in a row and it is
at least `min_age_s` old. The live scan watches this month (and last month for a while after midnight on the
1st); a slower backfill scan works through earlier months at a lower priority. Everything here is blocking
file-system work: the service runs it in a thread.
"""

from __future__ import annotations

import logging
import os
import time
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..config import CallLogSettings
from .filenames import ISO, parse_filename, parse_iso
from .store import CallLogStore

log = logging.getLogger("vetagent.calllog.watcher")

LIVE, BACKFILL = 1, 2


def wav_seconds(path: str) -> float | None:
    try:
        with wave.open(path, "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (OSError, EOFError, wave.Error, ZeroDivisionError):
        return None  # not a plain WAV; Deepgram reports the length after transcribing


def list_recordings(root: Path, months: list[str], pattern: str) -> list[str]:
    paths = []
    for month in months:
        d = root / month
        if d.is_dir():
            paths += [str(p) for p in d.glob(pattern) if p.is_file()]
    return paths


def scan(store: CallLogStore, cfg: CallLogSettings, tz: ZoneInfo, months: list[str], priority: int,
         stable_scans: int, now: datetime | None = None, keep_days: int = 0) -> int:
    """One pass over the given month folders. Returns how many jobs changed. A dropped NAS mount skips the pass.

    keep_days (keep_call_records_days): recordings already older than this are recorded as skipped, never sent,
    since retention would delete their transcript within the hour anyway."""
    now = now or datetime.now(timezone.utc)
    try:
        paths = list_recordings(Path(cfg.recordings_dir), months, cfg.recording_glob)
        stats = {p: os.stat(p) for p in paths}
    except OSError as exc:
        log.warning("could not read the recordings folder (%s); trying again next scan", exc)
        return 0

    existing = store.jobs_by_paths(paths)
    changed = 0
    now_s = now.strftime(ISO)
    for path in paths:
        if path in existing:
            continue
        parsed = parse_filename(os.path.basename(path), cfg.filename_regex, cfg.timestamp_format, tz)
        st = stats[path]
        started = parse_iso(parsed.started_at) or datetime.fromtimestamp(st.st_mtime, timezone.utc)
        if keep_days > 0 and now - started > timedelta(days=keep_days):
            job_id = store.insert_job(path, parsed, st.st_size, priority, state="skipped", now=now_s)
            if job_id is not None:
                store.mark_skipped(job_id, "older than keep_call_records_days")
                changed += 1
            continue
        # A file untouched for a day is long finished: no need to watch it grow.
        old = st.st_size > 0 and now.timestamp() - st.st_mtime >= 86400
        job_id = store.insert_job(path, parsed, st.st_size, priority, state="stable" if old else "detected",
                                  now=now_s)
        if job_id is not None:
            changed += 1
            if old:
                duration = wav_seconds(path)
                store.update_stability(job_id, size=st.st_size, stable_count=0, state="stable", stable_at=now_s,
                                       duration=duration)
                _maybe_skip(store, cfg, {"id": job_id, "extension": parsed.extension,
                                         "source_filename": os.path.basename(path)}, duration)

    for path, job in existing.items():
        if job["state"] not in ("detected", "stable") or path not in stats:
            continue
        st = stats[path]
        if job["state"] == "detected":
            age = (now - parse_iso(job["first_seen_at"])).total_seconds()
            if age >= cfg.stuck_after_s:
                store.mark_failed(job["id"], "the recording never finished growing; maybe the call never ended "
                                             "or the file is empty")
                changed += 1
                continue
        same = st.st_size == job["last_size"] and st.st_size > 0
        count = job["stable_count"] + 1 if same else 0
        state, stable_at, duration = job["state"], job["stable_at"], job["duration_seconds"]
        if state == "detected" and count >= stable_scans and now.timestamp() - st.st_mtime >= cfg.min_age_s:
            state, stable_at, duration = "stable", now_s, wav_seconds(path)
        if count != job["stable_count"] or st.st_size != job["last_size"] or state != job["state"]:
            store.update_stability(job["id"], size=st.st_size, stable_count=count, state=state,
                                   stable_at=stable_at, duration=duration)
            changed += 1
            if state == "stable" and job["state"] == "detected":
                _maybe_skip(store, cfg, job, duration)
    return changed


def _maybe_skip(store: CallLogStore, cfg: CallLogSettings, job: dict, duration: float | None) -> None:
    agent = {e.strip() for e in cfg.agent_extensions if e.strip()}
    if job["extension"] and job["extension"] in agent:
        store.mark_skipped(job["id"], "answered by the AI agent, which keeps its own transcript")
    elif duration is not None and duration < cfg.min_seconds:
        store.mark_skipped(job["id"], f"shorter than {cfg.min_seconds:g} seconds")
    else:
        log.info("recording finished: %s (%s)", job["source_filename"],
                 f"{duration:.0f}s" if duration is not None else "length unknown")


class Watcher:
    """Remembers when each scan last ran, so the service can call `tick()` on a short timer."""

    def __init__(self, store: CallLogStore, cfg: CallLogSettings, tz: ZoneInfo, clock=time.monotonic,
                 keep_days: int = 0):
        self.store, self.cfg, self.tz, self.clock, self.keep_days = store, cfg, tz, clock, keep_days
        self._last_live = self._last_backfill = None

    def tick(self) -> int:
        from .filenames import backfill_months, live_months

        changed = 0
        t = self.clock()
        local = datetime.now(self.tz)
        if self._last_live is None or t - self._last_live >= self.cfg.scan_interval_s:
            self._last_live = t
            changed += scan(self.store, self.cfg, self.tz,
                            live_months(local, self.cfg.month_dir_format, self.cfg.month_grace_hours),
                            LIVE, self.cfg.stable_scans, keep_days=self.keep_days)
        if self.cfg.backfill_months > 1 and (self._last_backfill is None
                                            or t - self._last_backfill >= self.cfg.backfill_scan_interval_s):
            self._last_backfill = t
            # Old months are not being written to any more: one look is enough to call a file finished.
            changed += scan(self.store, self.cfg, self.tz,
                            backfill_months(local, self.cfg.month_dir_format, self.cfg.backfill_months),
                            BACKFILL, 1, keep_days=self.keep_days)
        return changed
