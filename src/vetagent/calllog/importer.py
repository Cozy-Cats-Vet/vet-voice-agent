"""One-time import of the old call-log database, so its Whisper transcripts stay searchable.

Only finished transcripts are copied (state 'done'), with their call grouping. Everything else (queued,
failed) is left for the new watcher to pick up again if it is inside the backfill window. Imported calls
get no summary unless asked (`summarize=True` queues them for Claude).

The old container mounted the NAS at /mnt/nas/recordings and kept transcripts as .txt files in its
`transcriber-data` volume; both paths are rewritten to where they are mounted now.
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from .filenames import ParsedName
from .store import CallLogStore

log = logging.getLogger("vetagent.calllog.importer")


def _remap(path: str, old_prefix: str, new_prefix: str) -> str:
    if old_prefix and path.startswith(old_prefix.rstrip("/") + "/"):
        return new_prefix.rstrip("/") + path[len(old_prefix.rstrip("/")):]
    return path


def import_old(store: CallLogStore, old_db: Path, *, old_recordings: str = "/mnt/nas/recordings",
               recordings: str = "/mnt/recordings", old_transcripts: str = "/data/transcripts",
               transcripts: str | None = None, summarize: bool = False) -> dict:
    src = sqlite3.connect(f"file:{old_db}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    counts = {"imported": 0, "already_there": 0, "no_transcript": 0}
    try:
        rows = src.execute("SELECT * FROM jobs WHERE state='done' ORDER BY id").fetchall()
        for r in rows:
            path = _remap(r["source_path"], old_recordings, recordings)
            text = None
            if r["transcript_path"]:
                tpath = _remap(r["transcript_path"], old_transcripts, transcripts) if transcripts else r["transcript_path"]
                try:
                    text = Path(tpath).read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    text = None
            if text is None:  # fall back to the search index copy
                fts = src.execute("SELECT transcript_text FROM transcripts_fts WHERE job_id=?", (r["id"],)).fetchone()
                text = fts[0].strip() if fts and fts[0] else None
            if text is None:
                counts["no_transcript"] += 1
                continue
            parsed = ParsedName(r["remote_number"], r["extension"], r["call_started_at"], r["call_direction"])
            job_id = store.insert_job(path, parsed, 0, r["priority"] if r["priority"] is not None else 1,
                                      state="stable", now=r["first_seen_at"])
            if job_id is None:
                counts["already_there"] += 1
                continue
            store.update_stability(job_id, size=0, stable_count=0, state="stable", stable_at=r["stable_at"],
                                   duration=r["duration_seconds"])
            store.save_transcript(job_id, text, [], r["transcript_engine"] or "faster-whisper",
                                  r["transcript_model"] or "", r["duration_seconds"])
            if r["linkedid"]:
                store.set_linkedid(job_id, r["linkedid"])
            if not summarize:
                store._write("UPDATE jobs SET needs_summary=0 WHERE id=?", (job_id,))
            counts["imported"] += 1
    finally:
        src.close()
    if not summarize:
        store._write("UPDATE jobs SET needs_summary=0 WHERE transcript_engine!='deepgram'")
    log.info("old call-log import: %s", counts)
    return counts
