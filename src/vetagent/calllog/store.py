"""The staff-call database: one row per recording (a "job"), the AMI call legs that join recordings of one
call, full-text search over transcripts, and one summary per call.

Ported from call-log's db/schema.sql and db/store.py. SQLite in WAL mode, one connection shared by the
portal's threads behind a lock (writes are small and quick; the slow parts, Deepgram and Claude, happen
outside it). Times are ISO 8601 UTC strings.

Job states: detected (file seen, maybe still being written) -> stable (finished) -> transcribing -> done.
Side exits: failed (retried after retry_after_s until max_attempts), skipped (an AI agent call, or too short).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .filenames import ISO, ParsedName, digits, now_iso, parse_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    source_path          TEXT NOT NULL UNIQUE,
    source_filename      TEXT NOT NULL,
    remote_number        TEXT,
    remote_number_digits TEXT,
    call_direction       TEXT,
    extension            TEXT,
    call_started_at      TEXT,
    duration_seconds     REAL,
    first_seen_at        TEXT NOT NULL,
    last_size            INTEGER NOT NULL,
    stable_count         INTEGER NOT NULL DEFAULT 0,
    stable_at            TEXT,
    state                TEXT NOT NULL DEFAULT 'detected',
    attempt_count        INTEGER NOT NULL DEFAULT 0,
    last_error           TEXT,
    transcript_text      TEXT,
    utterances_json      TEXT,
    transcript_engine    TEXT,
    transcript_model     TEXT,
    linkedid             TEXT,
    priority             INTEGER NOT NULL DEFAULT 1,  -- 0 on demand, 1 live, 2 backfill; lower goes first
    needs_summary        INTEGER NOT NULL DEFAULT 0,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_state_priority ON jobs(state, priority, first_seen_at);
CREATE INDEX IF NOT EXISTS idx_jobs_started ON jobs(call_started_at);
CREATE INDEX IF NOT EXISTS idx_jobs_linkedid ON jobs(linkedid);
CREATE INDEX IF NOT EXISTS idx_jobs_needs_summary ON jobs(needs_summary);

CREATE TABLE IF NOT EXISTS call_legs (
    uniqueid      TEXT PRIMARY KEY,
    linkedid      TEXT,
    callerid_num  TEXT,
    exten         TEXT,
    channel       TEXT,
    started_at    TEXT,
    hangup_at     TEXT,
    cause         TEXT,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_call_legs_started ON call_legs(started_at);

CREATE TABLE IF NOT EXISTS summaries (
    group_key     TEXT PRIMARY KEY,
    job_ids       TEXT NOT NULL,          -- JSON list: the legs this summary covers
    data          TEXT,                   -- JSON from summary.py; NULL until it succeeds
    model         TEXT,
    created_at    TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT,
    retry_at      TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5(job_id UNINDEXED, transcript_text);
"""

TERMINAL = ("done", "failed", "skipped")
# What the calls list needs from each leg: everything but the transcript itself, which can be large.
LIST_COLUMNS = ("id, source_path, source_filename, remote_number, remote_number_digits, call_direction, extension,"
                " call_started_at, duration_seconds, first_seen_at, state, attempt_count, last_error, linkedid,"
                " needs_summary, updated_at")


def group_key_of(row) -> str:
    return row["linkedid"] or f"job-{row['id']}"


def _fts_query(q: str) -> str:
    """Every word must appear (prefix match on the last one), with FTS syntax characters neutralised."""
    words = [w for w in "".join(c if c.isalnum() or c in "'" else " " for c in q).split() if w]
    if not words:
        return ""
    quoted = ['"' + w.replace('"', "") + '"' for w in words]
    quoted[-1] += "*"
    return " ".join(quoted)


class CallLogStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            # Deleted transcripts (retention) are overwritten on disk, not just unlinked from the tree.
            self.conn.execute("PRAGMA secure_delete=ON")
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def _write(self, sql: str, params=()) -> sqlite3.Cursor:
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur

    def _rows(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    # ---- finding recordings (watcher) ---------------------------------------------------

    def insert_job(self, path: str, parsed: ParsedName, size: int, priority: int, *, state: str = "detected",
                   now: str | None = None) -> int | None:
        now = now or now_iso()
        try:
            cur = self._write(
                "INSERT INTO jobs (source_path, source_filename, remote_number, remote_number_digits, call_direction,"
                " extension, call_started_at, first_seen_at, last_size, state, priority, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, Path(path).name, parsed.remote_number, digits(parsed.remote_number), parsed.direction,
                 parsed.extension, parsed.started_at, now, size, state, priority, now))
        except sqlite3.IntegrityError:
            return None
        return cur.lastrowid

    def jobs_by_paths(self, paths: list[str]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for i in range(0, len(paths), 500):
            chunk = paths[i:i + 500]
            rows = self._rows(f"SELECT * FROM jobs WHERE source_path IN ({','.join('?' * len(chunk))})", chunk)
            out.update({r["source_path"]: dict(r) for r in rows})
        return out

    def update_stability(self, job_id: int, *, size: int, stable_count: int, state: str,
                         stable_at: str | None, duration: float | None) -> None:
        self._write("UPDATE jobs SET last_size=?, stable_count=?, state=?, stable_at=?, duration_seconds=?,"
                    " updated_at=? WHERE id=?", (size, stable_count, state, stable_at, duration, now_iso(), job_id))

    def mark_failed(self, job_id: int, error: str) -> None:
        self._write("UPDATE jobs SET state='failed', last_error=?, updated_at=? WHERE id=?",
                    (error[:2000], now_iso(), job_id))

    def mark_skipped(self, job_id: int, reason: str) -> None:
        self._write("UPDATE jobs SET state='skipped', last_error=?, needs_summary=0, updated_at=? WHERE id=?",
                    (reason, now_iso(), job_id))

    def jobs_in_state(self, state: str) -> list[dict]:
        return [dict(r) for r in self._rows(f"SELECT {LIST_COLUMNS} FROM jobs WHERE state=?", (state,))]

    # ---- transcription (worker) ---------------------------------------------------------

    def recover_interrupted(self) -> int:
        """Jobs left 'transcribing' by a restart go back in the queue (nothing else can be running them)."""
        return self._write("UPDATE jobs SET state='stable', updated_at=? WHERE state='transcribing'",
                           (now_iso(),)).rowcount

    def requeue_retryable(self, max_attempts: int, retry_after_s: float, now: datetime | None = None) -> int:
        cutoff = ((now or datetime.now(timezone.utc)) - timedelta(seconds=retry_after_s)).strftime(ISO)
        return self._write("UPDATE jobs SET state='stable', updated_at=? WHERE state='failed' AND attempt_count>0"
                           " AND attempt_count<? AND updated_at<=?", (now_iso(), max_attempts, cutoff)).rowcount

    def claim_next(self) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM jobs WHERE state='stable' ORDER BY priority, first_seen_at"
                                    " LIMIT 1").fetchone()
            if row is None:
                return None
            self.conn.execute("UPDATE jobs SET state='transcribing', attempt_count=attempt_count+1, updated_at=?"
                              " WHERE id=?", (now_iso(), row["id"]))
            self.conn.commit()
            return dict(row) | {"attempt_count": row["attempt_count"] + 1}

    def save_transcript(self, job_id: int, text: str, utterances: list[dict], engine: str, model: str,
                        duration: float | None) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE jobs SET state='done', transcript_text=?, utterances_json=?, transcript_engine=?,"
                " transcript_model=?, duration_seconds=COALESCE(?, duration_seconds), last_error=NULL,"
                " needs_summary=1, updated_at=? WHERE id=?",
                (text, json.dumps(utterances), engine, model, duration, now_iso(), job_id))
            self.conn.execute("DELETE FROM transcripts_fts WHERE job_id=?", (job_id,))
            self.conn.execute("INSERT INTO transcripts_fts (job_id, transcript_text) VALUES (?,?)", (job_id, text))
            self.conn.commit()

    def requeue(self, job_id: int) -> bool:
        """Staff pressed Requeue: a failed or stuck job goes back in the queue with fresh attempts."""
        return self._write("UPDATE jobs SET state='stable', attempt_count=0, last_error=NULL, priority=0,"
                           " updated_at=? WHERE id=? AND state IN ('failed','transcribing','skipped')",
                           (now_iso(), job_id)).rowcount == 1

    # ---- AMI call legs and grouping -------------------------------------------------------

    def record_leg(self, uniqueid: str, *, linkedid: str | None, callerid_num: str | None, exten: str | None,
                   channel: str | None, started_at: str) -> None:
        self._write("INSERT INTO call_legs (uniqueid, linkedid, callerid_num, exten, channel, started_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?) ON CONFLICT(uniqueid) DO UPDATE SET"
                    " linkedid=COALESCE(excluded.linkedid, linkedid), updated_at=excluded.updated_at",
                    (uniqueid, linkedid, callerid_num, exten, channel, started_at, now_iso()))

    def record_hangup(self, uniqueid: str, hangup_at: str, cause: str | None) -> None:
        self._write("UPDATE call_legs SET hangup_at=?, cause=?, updated_at=? WHERE uniqueid=?",
                    (hangup_at, cause, now_iso(), uniqueid))

    def jobs_to_correlate(self, within_days: float = 2, limit: int = 1000) -> list[dict]:
        """Recent recordings not yet joined to a call (AMI legs are only kept for a few days anyway)."""
        since = (datetime.now(timezone.utc) - timedelta(days=within_days)).strftime(ISO)
        return [dict(r) for r in self._rows(
            "SELECT * FROM jobs WHERE linkedid IS NULL AND call_started_at >= ? AND state!='detected'"
            " ORDER BY call_started_at DESC LIMIT ?", (since, limit))]

    def legs_near(self, started_at: str, window_s: float) -> list[dict]:
        t = parse_iso(started_at)
        lo = (t - timedelta(seconds=window_s)).strftime(ISO)
        hi = (t + timedelta(seconds=window_s)).strftime(ISO)
        legs = [dict(r) for r in self._rows("SELECT * FROM call_legs WHERE linkedid IS NOT NULL AND started_at"
                                            " BETWEEN ? AND ?", (lo, hi))]
        legs.sort(key=lambda leg: abs((parse_iso(leg["started_at"]) - t).total_seconds()))
        return legs

    def set_linkedid(self, job_id: int, linkedid: str) -> None:
        with self._lock:
            row = self.conn.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
            redo = 1 if row and row["state"] == "done" else 0
            self.conn.execute("UPDATE jobs SET linkedid=?, needs_summary=MAX(needs_summary, ?), updated_at=?"
                              " WHERE id=?", (linkedid, redo, now_iso(), job_id))
            self.conn.execute("DELETE FROM summaries WHERE group_key=?", (f"job-{job_id}",))
            if redo:  # the call this leg joined gets a new summary that covers it
                self.conn.execute("UPDATE jobs SET needs_summary=1 WHERE linkedid=? AND state='done'", (linkedid,))
            self.conn.commit()

    def prune_legs(self, older_than_days: float = 7) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).strftime(ISO)
        return self._write("DELETE FROM call_legs WHERE started_at < ?", (cutoff,)).rowcount

    # ---- calls (groups of legs) -----------------------------------------------------------

    def members(self, group_key: str) -> list[dict]:
        if group_key.startswith("job-"):
            try:
                rows = self._rows("SELECT * FROM jobs WHERE id=? AND linkedid IS NULL", (int(group_key[4:]),))
            except ValueError:
                return []
        else:
            rows = self._rows("SELECT * FROM jobs WHERE linkedid=?", (group_key,))
        return sorted((dict(r) for r in rows), key=lambda r: r["call_started_at"] or r["first_seen_at"])

    def groups_needing_summary(self, settle_s: float, now: datetime | None = None) -> list[str]:
        now = now or datetime.now(timezone.utc)
        keys = [group_key_of(r) for r in self._rows("SELECT id, linkedid FROM jobs WHERE needs_summary=1")]
        ready = []
        for key in dict.fromkeys(keys):
            legs = self.members(key)
            if not legs or any(leg["state"] not in TERMINAL for leg in legs):
                continue
            newest = max((parse_iso(leg["updated_at"]) for leg in legs), default=now)
            if (now - newest).total_seconds() < settle_s:
                continue
            s = self.summary(key)
            if s and s["retry_at"] and parse_iso(s["retry_at"]) > now:
                continue
            ready.append(key)
        return ready

    def summary(self, group_key: str) -> dict | None:
        rows = self._rows("SELECT * FROM summaries WHERE group_key=?", (group_key,))
        if not rows:
            return None
        s = dict(rows[0])
        s["data"] = json.loads(s["data"]) if s["data"] else None
        return s

    def save_summary(self, group_key: str, job_ids: list[int], data: dict | None, model: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO summaries (group_key, job_ids, data, model, created_at, attempt_count) VALUES (?,?,?,?,?,0)"
                " ON CONFLICT(group_key) DO UPDATE SET job_ids=excluded.job_ids, data=excluded.data,"
                " model=excluded.model, created_at=excluded.created_at, attempt_count=0, last_error=NULL, retry_at=NULL",
                (group_key, json.dumps(job_ids), json.dumps(data) if data is not None else None, model, now_iso()))
            self.conn.execute(f"UPDATE jobs SET needs_summary=0 WHERE id IN ({','.join('?' * len(job_ids))})", job_ids)
            self.conn.commit()

    def summary_failed(self, group_key: str, job_ids: list[int], error: str, retry_at: str,
                       give_up: bool) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO summaries (group_key, job_ids, attempt_count, last_error, retry_at) VALUES (?,?,1,?,?)"
                " ON CONFLICT(group_key) DO UPDATE SET attempt_count=attempt_count+1, last_error=excluded.last_error,"
                " retry_at=excluded.retry_at", (group_key, json.dumps(job_ids), error[:2000], retry_at))
            if give_up:
                self.conn.execute(f"UPDATE jobs SET needs_summary=0 WHERE id IN ({','.join('?' * len(job_ids))})",
                                  job_ids)
            self.conn.commit()

    def summary_attempts(self, group_key: str) -> int:
        s = self.summary(group_key)
        return s["attempt_count"] if s else 0

    def list_calls(self, *, since: str | None = None, until: str | None = None, q: str = "") -> list[dict]:
        """Every call (group of legs) in the window, newest first, with its summary. For the portal's calls list,
        so the legs carry no transcript text (members() has it)."""
        where, params = ["state!='skipped'"], []
        if since:
            where.append("COALESCE(call_started_at, first_seen_at) >= ?")
            params.append(since)
        if until:
            where.append("COALESCE(call_started_at, first_seen_at) < ?")
            params.append(until)
        if q.strip():
            ids = self.search_ids(q)
            if not ids:
                return []
            where.append(f"(id IN ({','.join('?' * len(ids))}) OR linkedid IN"
                         f" (SELECT linkedid FROM jobs WHERE id IN ({','.join('?' * len(ids))})))")
            params += ids + ids
        rows = self._rows(f"SELECT {LIST_COLUMNS} FROM jobs WHERE {' AND '.join(where)}", params)
        groups: dict[str, list[dict]] = {}
        for r in rows:
            groups.setdefault(group_key_of(r), []).append(dict(r))
        summaries = {}
        if groups:
            keys = list(groups)
            for i in range(0, len(keys), 500):
                chunk = keys[i:i + 500]
                for s in self._rows(f"SELECT group_key, data FROM summaries WHERE group_key IN"
                                    f" ({','.join('?' * len(chunk))})", chunk):
                    summaries[s["group_key"]] = json.loads(s["data"]) if s["data"] else None
        out = []
        for key, legs in groups.items():
            legs.sort(key=lambda r: r["call_started_at"] or r["first_seen_at"])
            out.append({"group_key": key, "legs": legs, "summary": summaries.get(key)})
        out.sort(key=lambda c: c["legs"][0]["call_started_at"] or c["legs"][0]["first_seen_at"], reverse=True)
        return out

    def search_ids(self, q: str, limit: int = 2000) -> list[int]:
        """Jobs whose transcript, summary or phone number matches."""
        ids: set[int] = set()
        fts = _fts_query(q)
        if fts:
            try:
                ids |= {int(r["job_id"]) for r in self._rows(
                    "SELECT job_id FROM transcripts_fts WHERE transcripts_fts MATCH ? LIMIT ?", (fts, limit))}
            except sqlite3.OperationalError:
                pass
        d = digits(q)
        if d and len(d) >= 3:
            ids |= {r["id"] for r in self._rows("SELECT id FROM jobs WHERE remote_number_digits LIKE ? LIMIT ?",
                                                (f"%{d}%", limit))}
        like = f"%{q.strip().lower()}%"
        for s in self._rows("SELECT job_ids FROM summaries WHERE lower(data) LIKE ? LIMIT ?", (like, limit)):
            ids |= set(json.loads(s["job_ids"]))
        return sorted(ids)

    def job(self, job_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM jobs WHERE id=?", (job_id,))
        return dict(rows[0]) if rows else None

    def pending(self, limit: int = 100) -> tuple[dict, list[dict]]:
        counts = {r["state"]: r["n"] for r in self._rows(
            "SELECT state, COUNT(*) AS n FROM jobs WHERE state IN ('detected','stable','transcribing','failed')"
            " GROUP BY state")}
        queued_s = self._rows("SELECT COALESCE(SUM(duration_seconds),0) AS s FROM jobs WHERE state IN"
                              " ('stable','transcribing')")[0]["s"]
        rows = [dict(r) for r in self._rows(
            "SELECT * FROM jobs WHERE state IN ('detected','stable','transcribing','failed')"
            " ORDER BY CASE state WHEN 'transcribing' THEN 0 WHEN 'failed' THEN 3 ELSE 1 END, priority, first_seen_at"
            " LIMIT ?", (limit,))]
        waiting_summaries = self._rows("SELECT COUNT(DISTINCT COALESCE(linkedid, 'job-' || id)) AS n FROM jobs"
                                       " WHERE needs_summary=1")[0]["n"]
        return {"counts": counts, "queued_seconds": queued_s, "summaries": waiting_summaries}, rows

    def delete_older_than(self, days: int) -> int:
        """keep_call_records_days: drop transcripts and summaries of old calls (the recordings stay on the NAS)."""
        if days <= 0:
            return 0
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime(ISO)
        with self._lock:
            old = [r["id"] for r in self.conn.execute(
                "SELECT id FROM jobs WHERE COALESCE(call_started_at, first_seen_at) < ?", (cutoff,))]
            if not old:
                return 0
            for i in range(0, len(old), 500):
                chunk = old[i:i + 500]
                marks = ",".join("?" * len(chunk))
                self.conn.execute(f"DELETE FROM transcripts_fts WHERE job_id IN ({marks})", chunk)
                # Keep the row so the watcher doesn't transcribe the recording again; drop what was said.
                self.conn.execute(f"UPDATE jobs SET state='skipped', transcript_text=NULL, utterances_json=NULL,"
                                  f" needs_summary=0, last_error='older than keep_call_records_days'"
                                  f" WHERE id IN ({marks})", chunk)
                self.conn.execute(f"DELETE FROM summaries WHERE group_key IN"
                                  f" (SELECT 'job-' || id FROM jobs WHERE id IN ({marks}))", chunk)
            self.conn.execute("DELETE FROM summaries WHERE group_key IN (SELECT linkedid FROM jobs WHERE"
                              " linkedid IS NOT NULL GROUP BY linkedid HAVING SUM(state!='skipped')=0)")
            self.conn.commit()
            return len(old)
