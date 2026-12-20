"""The staff-call pipeline as background tasks inside the portal process.

call-log ran four processes (watcher, orchestrator, AMI listener, web). With Whisper gone the heavy work is
an HTTPS request, so here they are asyncio tasks started and stopped with the portal:

    watch      every few seconds: scan the NAS for new and finished recordings (in a thread)
    transcribe `parallel` workers: claim the next finished recording, send it to Deepgram, save the transcript
    group      every 30 s: join recordings of one call using AMI legs (fed by on_ami_event)
    summarize  every 15 s: once a call's legs are all transcribed and settled, ask Claude for a summary
    tidy       hourly: retry failures after their wait, drop old AMI legs, apply keep_call_records_days
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from ..config import Settings
from ..script import Script
from . import grouping
from .filenames import ISO
from .store import CallLogStore
from .summary import SummaryError, summarize
from .transcribe import TranscriptionError, transcribe
from .watcher import Watcher

log = logging.getLogger("vetagent.calllog")


class CallLogService:
    def __init__(self, settings: Settings, tz: ZoneInfo, load_script: Callable[[], Script], *,
                 store: CallLogStore | None = None, anthropic_client=None, http: httpx.AsyncClient | None = None):
        self.settings = settings
        self.cfg = settings.calllog
        self.tz = tz
        self.load_script = load_script
        self.store = store or CallLogStore(settings.resolve(self.cfg.db))
        self.watcher = Watcher(self.store, self.cfg, tz, keep_days=settings.keep_call_records_days)
        self.deepgram_key = settings.stt.api_key or os.environ.get("DEEPGRAM_API_KEY", "")
        self._anthropic = anthropic_client
        self._http = http
        self._tasks: list[asyncio.Task] = []
        self.ami_events = 0
        self.last_error = ""

    # ---- AMI ------------------------------------------------------------------------------

    def on_ami_event(self, event: dict) -> None:
        if event.get("Event") in ("Newchannel", "Hangup"):
            self.ami_events += 1
            grouping.on_ami_event(self.store, event)

    # ---- steps (each callable on its own from tests) --------------------------------------

    async def watch_once(self) -> int:
        return await asyncio.to_thread(self.watcher.tick)

    async def transcribe_once(self) -> bool:
        """Transcribe the next queued recording. Returns False when the queue is empty."""
        job = self.store.claim_next()
        if job is None:
            return False
        try:
            keyterms = list(self.settings.stt.keyterms)
            t = await transcribe(job["source_path"], self.cfg, self.deepgram_key, self._client(), keyterms)
        except TranscriptionError as exc:
            self.last_error = str(exc)
            final = job["attempt_count"] >= self.cfg.max_attempts
            log.warning("transcription failed for %s (attempt %d of %d): %s%s", job["source_filename"],
                        job["attempt_count"], self.cfg.max_attempts, exc, "; giving up" if final else "")
            self.store.mark_failed(job["id"], str(exc))
            return True
        self.store.save_transcript(job["id"], t.text, t.utterances, t.engine, t.model, t.duration)
        log.info("transcribed %s (%s)", job["source_filename"], f"{t.duration:.0f}s" if t.duration else "?")
        return True

    async def summarize_once(self, now: datetime | None = None) -> int:
        done = 0
        keys = await asyncio.to_thread(self.store.groups_needing_summary, self.cfg.settle_s, now)
        for key in keys:
            legs = self.store.members(key)
            job_ids = [leg["id"] for leg in legs]
            heard = [leg for leg in legs if leg["state"] == "done" and (leg["transcript_text"] or "").strip()]
            if not heard:  # all legs failed, skipped or silent: nothing to summarize
                self.store.save_summary(key, job_ids, None, "")
                continue
            try:
                data = await summarize(self._claude(), self.cfg.summary_model, self.cfg.summary_effort,
                                       self.load_script(), heard, self.tz)
            except SummaryError as exc:
                attempts = self.store.summary_attempts(key) + 1
                give_up = attempts >= self.cfg.max_attempts
                retry_at = (datetime.now(timezone.utc) + timedelta(seconds=self.cfg.retry_after_s)).strftime(ISO)
                self.store.summary_failed(key, job_ids, str(exc), retry_at, give_up)
                self.last_error = str(exc)
                log.warning("summary failed for call %s (attempt %d): %s", key, attempts, exc)
                continue
            self.store.save_summary(key, job_ids, data, self.cfg.summary_model)
            done += 1
        return done

    def tidy_once(self) -> None:
        self.store.requeue_retryable(self.cfg.max_attempts, self.cfg.retry_after_s)
        self.fail_vanished()
        self.store.prune_legs()

    def prune_old(self) -> int:
        """Clear staff-call transcripts and summaries older than keep_call_records_days (run nightly by the portal)."""
        removed = self.store.delete_older_than(self.settings.keep_call_records_days)
        if removed:
            log.info("removed transcripts of %d staff-call recordings older than %d days", removed,
                     self.settings.keep_call_records_days)
        return removed

    def fail_vanished(self) -> int:
        """Recordings that disappeared from the NAS before they finished: the watcher only looks at files that are
        there, so without this they would wait forever (and hold back their call's summary). A month folder that
        isn't there at all (NAS not mounted) is left alone."""
        gone = 0
        for job in self.store.jobs_in_state("detected"):
            path = job["source_path"]
            if os.path.isdir(os.path.dirname(path)) and not os.path.exists(path):
                self.store.mark_failed(job["id"], "the recording disappeared from the NAS before it finished")
                gone += 1
        return gone

    # ---- clients ---------------------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient()
        return self._http

    def _claude(self):
        if self._anthropic is None:
            import anthropic

            self._anthropic = anthropic.AsyncAnthropic(max_retries=2, timeout=120)
        return self._anthropic

    # ---- lifecycle -------------------------------------------------------------------------

    def status(self) -> dict:
        counts, _ = self.store.pending(limit=0)
        return {"running": bool(self._tasks), "ami_events": self.ami_events, "last_error": self.last_error,
                **counts}

    async def start(self) -> None:
        if not self.deepgram_key:
            log.error("Staff calls: no Deepgram key (stt.api_key / DEEPGRAM_API_KEY); recordings will fail")
        if not os.path.isdir(self.cfg.recordings_dir):
            log.error("Staff calls: recordings folder %s is not there; is the NAS mounted?", self.cfg.recordings_dir)
        n = self.store.recover_interrupted()
        if n:
            log.info("Staff calls: %d recording(s) were mid-transcription at the last stop; queued again", n)
        self._tasks = [
            asyncio.create_task(self._loop("watch", self.watch_once, 5), name="calllog-watch"),
            *[asyncio.create_task(self._worker(), name=f"calllog-transcribe-{i}")
              for i in range(max(1, self.cfg.parallel))],
            asyncio.create_task(self._loop("group", self._group, 30), name="calllog-group"),
            asyncio.create_task(self._loop("summarize", self.summarize_once, 15), name="calllog-summarize"),
            asyncio.create_task(self._loop("tidy", lambda: asyncio.to_thread(self.tidy_once), 3600),
                                name="calllog-tidy"),
        ]
        log.info("Staff calls: watching %s", self.cfg.recordings_dir)

    async def _group(self) -> int:
        return await asyncio.to_thread(grouping.correlate_once, self.store, self.cfg.group_window_s)

    async def _loop(self, name: str, step, every_s: float) -> None:
        while True:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{name}: {exc}"
                log.exception("staff calls: %s step failed", name)
            await asyncio.sleep(every_s)

    async def _worker(self) -> None:
        while True:
            try:
                busy = await self.transcribe_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"transcribe: {exc}"
                log.exception("staff calls: transcription worker failed")
                busy = False
            if not busy:
                await asyncio.sleep(5)

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._tasks = []
        if self._http is not None:
            await self._http.aclose()
        self.store.close()
