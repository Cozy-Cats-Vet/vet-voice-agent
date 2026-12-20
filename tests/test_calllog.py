"""Staff calls (vetagent.calllog): file names, finding finished recordings, Deepgram, Claude summaries, call
grouping, the old call-log import, and the portal pages."""

from __future__ import annotations

import json
import os
import sqlite3
import struct
import time
import wave
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from starlette.testclient import TestClient

from vetagent.calllog import grouping
from vetagent.calllog.filenames import ISO, backfill_months, live_months, parse_filename
from vetagent.calllog.importer import import_old
from vetagent.calllog.service import CallLogService
from vetagent.calllog.store import CallLogStore
from vetagent.calllog.summary import SCHEMA, build_prompt, red_flags
from vetagent.calllog.transcribe import parse_response, request_params, transcribe
from vetagent.calllog.watcher import BACKFILL, LIVE, scan
from vetagent.config import CallLogSettings
from vetagent.web.app import create_app

TZ = ZoneInfo("America/New_York")
REGEX = CallLogSettings().filename_regex

DG_BODY = {
    "metadata": {"duration": 42.5, "model_info": {"abc": {"name": "general-nova-3", "version": "2026"}}},
    "results": {
        "channels": [{"alternatives": [{"transcript": "hello this is the clinic my cat Biscuit is vomiting"}]}],
        "utterances": [
            {"start": 3.0, "end": 5.0, "speaker": 1, "transcript": "My cat Biscuit has been vomiting since this morning."},
            {"start": 0.2, "end": 2.0, "speaker": 0, "transcript": "Cozy Cats, this is Sam."},
        ],
    },
}

SUMMARY = {"client_name": "Dana Morales", "pets": ["Biscuit"], "reason": "Vomiting since this morning",
           "outcome": "appointment_booked", "outcome_detail": "Booked today at 3 PM", "follow_up_needed": True,
           "follow_up": "Call back with lab results tomorrow", "urgency": "same_day",
           "summary": "Dana called about Biscuit vomiting. Booked for 3 PM today."}


def epoch(dt: datetime) -> int:
    return int(dt.timestamp())


def write_wav(path, seconds=5.0, rate=8000):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack("<h", 0) * int(seconds * rate))
    return path


def age(path, seconds):
    t = time.time() - seconds
    os.utime(path, (t, t))


@pytest.fixture
def cfg(tmp_path):
    return CallLogSettings(enabled=True, recordings_dir=str(tmp_path / "nas"), db=str(tmp_path / "calllog.sqlite"),
                           stable_scans=2, min_age_s=0, settle_s=0, retry_after_s=0, backfill_months=3,
                           agent_extensions=["6000"])


@pytest.fixture
def store(cfg):
    s = CallLogStore(cfg.db)
    yield s
    s.close()


def month_dir(cfg, when=None):
    from pathlib import Path

    return Path(cfg.recordings_dir) / (when or datetime.now(TZ)).strftime(cfg.month_dir_format)


# ---- file names and months ----------------------------------------------------------


def test_filenames_by_direction():
    t = 1766160000
    inbound = parse_filename(f"auto-{t}-+14105550142-101.wav", REGEX, "unix_epoch", TZ)
    assert inbound.direction == "inbound" and inbound.remote_number == "+14105550142" and inbound.extension == "101"
    assert inbound.started_at == datetime.fromtimestamp(t, timezone.utc).strftime(ISO)
    outbound = parse_filename(f"auto-{t}-105-4435550199.wav", REGEX, "unix_epoch", TZ)
    assert (outbound.direction, outbound.remote_number, outbound.extension) == ("outbound", "4435550199", "105")
    transfer = parse_filename(f"auto-{t}-2147483647-102.wav", REGEX, "unix_epoch", TZ)
    assert transfer.direction == "internal_transfer" and transfer.remote_number is None
    assert parse_filename("something-else.wav", REGEX, "unix_epoch", TZ).direction is None


def test_live_and_backfill_months():
    now = datetime(2026, 1, 1, 6, 0, tzinfo=TZ)
    assert live_months(now, "%Y-%m", 24) == ["2025-12", "2026-01"]  # first hours of a month: last month too
    assert live_months(now.replace(day=5), "%Y-%m", 24) == ["2026-01"]
    assert backfill_months(now, "%Y-%m", 3) == ["2025-12", "2025-11"]
    assert backfill_months(now, "%Y-%m", 1) == []


# ---- watcher ----------------------------------------------------------------------


def test_recording_counts_as_finished_only_once_it_stops_growing(cfg, store):
    f = write_wav(month_dir(cfg) / f"auto-{epoch(datetime.now())}-+14105550142-101.wav")
    months = [datetime.now(TZ).strftime("%Y-%m")]
    assert scan(store, cfg, TZ, months, LIVE, cfg.stable_scans) == 1
    job = store.jobs_by_paths([str(f)])[str(f)]
    assert job["state"] == "detected" and job["remote_number_digits"] == "14105550142"
    with open(f, "ab") as fh:  # still being written: the count starts over
        fh.write(b"\0" * 800)
    scan(store, cfg, TZ, months, LIVE, cfg.stable_scans)
    scan(store, cfg, TZ, months, LIVE, cfg.stable_scans)
    assert store.jobs_by_paths([str(f)])[str(f)]["state"] == "detected"
    scan(store, cfg, TZ, months, LIVE, cfg.stable_scans)
    job = store.jobs_by_paths([str(f)])[str(f)]
    assert job["state"] == "stable" and job["duration_seconds"] == pytest.approx(5.05, abs=0.1)


def test_agent_calls_and_hang_ups_are_skipped_and_old_files_need_no_watching(cfg, store):
    d = month_dir(cfg)
    agent = write_wav(d / f"auto-{epoch(datetime.now())}-+14105550142-6000.wav")
    short = write_wav(d / f"auto-{epoch(datetime.now())}-+14105550143-101.wav", seconds=1)
    for f in (agent, short):
        age(f, 2 * 86400)
    scan(store, cfg, TZ, [d.name], BACKFILL, 1)
    jobs = store.jobs_by_paths([str(agent), str(short)])
    assert jobs[str(agent)]["state"] == "skipped" and "AI agent" in jobs[str(agent)]["last_error"]
    assert jobs[str(short)]["state"] == "skipped"
    assert store.claim_next() is None


def test_a_recording_that_vanishes_before_it_finishes_is_failed(settings, cfg, store, script):
    svc = make_service(settings, cfg, store, script, FakeClaude([]), lambda r: httpx.Response(500))
    f = write_wav(month_dir(cfg) / f"auto-{epoch(datetime.now())}-+14105550142-101.wav")
    scan(store, cfg, TZ, [month_dir(cfg).name], LIVE, cfg.stable_scans)
    f.unlink()
    assert svc.fail_vanished() == 1
    job = store.jobs_by_paths([str(f)])[str(f)]
    assert job["state"] == "failed" and "disappeared" in job["last_error"]


def test_an_unmounted_nas_fails_nothing(settings, cfg, store, script):
    svc = make_service(settings, cfg, store, script, FakeClaude([]), lambda r: httpx.Response(500))
    f = write_wav(month_dir(cfg) / f"auto-{epoch(datetime.now())}-+14105550142-101.wav")
    scan(store, cfg, TZ, [month_dir(cfg).name], LIVE, cfg.stable_scans)
    f.unlink()
    month_dir(cfg).rmdir()
    assert svc.fail_vanished() == 0


def test_missing_nas_skips_the_scan(cfg, store, monkeypatch):
    import vetagent.calllog.watcher as w

    def boom(*a):
        raise OSError("Stale file handle")

    monkeypatch.setattr(w, "list_recordings", boom)
    assert scan(store, cfg, TZ, ["2026-12"], LIVE, 2) == 0


# ---- Deepgram ---------------------------------------------------------------------


def test_deepgram_request_keeps_audio_out_of_training_and_masks_cards(cfg):
    params = request_params(cfg, ["Cerenia", "Biscuit"])
    assert ("mip_opt_out", "true") in params and ("redact", "pci") in params
    assert ("diarize", "true") in params and ("keyterm", "Cerenia") in params
    cfg.multichannel = True
    assert ("multichannel", "true") in request_params(cfg, []) and ("diarize", "true") not in request_params(cfg, [])


def test_deepgram_response_becomes_speaker_turns(cfg):
    t = parse_response(DG_BODY, cfg)
    assert t.text.splitlines() == ["Speaker 1: Cozy Cats, this is Sam.",
                                   "Speaker 2: My cat Biscuit has been vomiting since this morning."]
    assert t.duration == 42.5 and t.model == "general-nova-3 2026"
    no_utts = parse_response({"results": {"channels": [{"alternatives": [{"transcript": "hi"}]}]}}, cfg)
    assert no_utts.text == "hi"


async def test_transcribe_posts_the_audio(cfg, tmp_path):
    f = write_wav(tmp_path / "a.wav")
    seen = {}

    def handler(request: httpx.Request):
        seen["auth"] = request.headers["authorization"]
        seen["type"] = request.headers["content-type"]
        seen["size"] = len(request.content)
        return httpx.Response(200, json=DG_BODY)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        t = await transcribe(str(f), cfg, "dg-key", http)
    assert seen == {"auth": "Token dg-key", "type": "audio/wav", "size": f.stat().st_size}
    assert "Biscuit" in t.text


# ---- summary ----------------------------------------------------------------------


class FakeClaude:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.messages = self

    async def create(self, **kw):
        self.calls.append(kw)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(r))])


def test_summary_prompt_uses_the_script_and_finds_red_flags(script):
    script.staff_calls.also_note = ["Note any deposit."]
    legs = [{"call_started_at": "2026-12-18T15:00:00Z", "call_direction": "inbound", "remote_number": "+14105550142",
             "extension": "101", "transcript_text": "Speaker 2: She can't breathe and her gums are blue"}]
    system, user = build_prompt(script, legs, TZ)
    assert script.clinic.name in system and "Note any deposit." in system
    assert "incoming call from +14105550142, extension 101" in user and "gums are blue" in user
    assert red_flags(script, legs)
    assert set(SCHEMA["required"]) == set(SCHEMA["properties"])


# ---- the whole pipeline -----------------------------------------------------------


def make_service(settings, cfg, store, script, claude, dg_handler):
    settings.calllog = cfg
    settings.stt.api_key = "dg-key"
    http = httpx.AsyncClient(transport=httpx.MockTransport(dg_handler))
    return CallLogService(settings, TZ, lambda: script, store=store, anthropic_client=claude, http=http)


def queue_recording(cfg, store, name, started=None):
    started = started or datetime.now(timezone.utc) - timedelta(minutes=5)
    f = write_wav(month_dir(cfg) / name.format(t=epoch(started)))
    age(f, 2 * 86400)
    scan(store, cfg, TZ, [month_dir(cfg).name], BACKFILL, 1)
    return f


async def test_recording_is_transcribed_then_summarized(settings, cfg, store, script):
    claude = FakeClaude([SUMMARY])
    svc = make_service(settings, cfg, store, script, claude, lambda r: httpx.Response(200, json=DG_BODY))
    f = queue_recording(cfg, store, "auto-{t}-+14105550142-101.wav")
    assert await svc.transcribe_once() is True
    assert await svc.transcribe_once() is False
    job = store.jobs_by_paths([str(f)])[str(f)]
    assert job["state"] == "done" and job["transcript_engine"] == "deepgram" and job["duration_seconds"] == 42.5
    assert await svc.summarize_once() == 1
    s = store.summary(f"job-{job['id']}")
    assert s["data"]["client_name"] == "Dana Morales" and s["data"]["red_flags"] == []
    req = claude.calls[0]
    assert req["output_config"]["format"]["type"] == "json_schema" and req["model"] == "claude-sonnet-5-5"
    assert "Biscuit has been vomiting" in req["messages"][0]["content"]
    assert await svc.summarize_once() == 0  # nothing left
    assert store.search_ids("vomiting") == [job["id"]] and store.search_ids("410-555-0142") == [job["id"]]
    assert store.search_ids("Morales") == [job["id"]]  # summary text is searchable too


async def test_failures_retry_then_give_up(settings, cfg, store, script):
    cfg.max_attempts = 2
    svc = make_service(settings, cfg, store, script, FakeClaude([]), lambda r: httpx.Response(500, text="boom"))
    f = queue_recording(cfg, store, "auto-{t}-+14105550142-101.wav")
    await svc.transcribe_once()
    job = store.jobs_by_paths([str(f)])[str(f)]
    assert job["state"] == "failed" and "500" in job["last_error"]
    svc.tidy_once()  # retry_after_s = 0: back in the queue
    await svc.transcribe_once()
    svc.tidy_once()
    assert store.jobs_by_paths([str(f)])[str(f)]["state"] == "failed"  # 2 of 2 tries used
    assert store.requeue(job["id"]) and store.claim_next()["id"] == job["id"]  # staff can still retry by hand


async def test_summary_failure_is_retried(settings, cfg, store, script):
    claude = FakeClaude([RuntimeError("overloaded"), SUMMARY])
    svc = make_service(settings, cfg, store, script, claude, lambda r: httpx.Response(200, json=DG_BODY))
    queue_recording(cfg, store, "auto-{t}-+14105550142-101.wav")
    await svc.transcribe_once()
    assert await svc.summarize_once() == 0
    assert await svc.summarize_once() == 1


async def test_restart_requeues_interrupted_work(cfg, store):
    queue_recording(cfg, store, "auto-{t}-+14105550142-101.wav")
    store.claim_next()
    assert store.claim_next() is None
    assert store.recover_interrupted() == 1 and store.claim_next() is not None


# ---- grouping ---------------------------------------------------------------------


async def test_transferred_call_is_one_call_with_one_summary(settings, cfg, store, script):
    claude = FakeClaude([SUMMARY])
    svc = make_service(settings, cfg, store, script, claude, lambda r: httpx.Response(200, json=DG_BODY))
    start = datetime.now(timezone.utc) - timedelta(minutes=10)
    a = queue_recording(cfg, store, "auto-{t}-+14105550142-101.wav", start)
    b = queue_recording(cfg, store, "auto-{t}-2147483647-102.wav", start + timedelta(seconds=40))
    for leg, ext, when in (("1.1", "101", start), ("1.2", "102", start + timedelta(seconds=40))):
        store.record_leg(leg, linkedid="1.1", callerid_num="+14105550142", exten=ext, channel=f"PJSIP/{ext}-1",
                         started_at=when.strftime(ISO))
    store.record_leg("9.9", linkedid="9.9", callerid_num="4435550000", exten="105", channel="PJSIP/105-9",
                     started_at=(start + timedelta(seconds=20)).strftime(ISO))  # another call at the same time
    assert grouping.correlate_once(store, cfg.group_window_s) == 2
    jobs = store.jobs_by_paths([str(a), str(b)])
    assert {j["linkedid"] for j in jobs.values()} == {"1.1"}
    await svc.transcribe_once()
    assert await svc.summarize_once() == 0  # the second leg isn't transcribed yet
    await svc.transcribe_once()
    assert await svc.summarize_once() == 1 and len(claude.calls) == 1
    assert "Leg 2" in claude.calls[0]["messages"][0]["content"]
    calls = store.list_calls()
    assert len(calls) == 1 and len(calls[0]["legs"]) == 2 and calls[0]["summary"]["pets"] == ["Biscuit"]


def test_ami_events_become_legs(store):
    svc_like = SimpleNamespace(store=store)
    grouping.on_ami_event(svc_like.store, {"Event": "Newchannel", "Uniqueid": "5.1", "Linkedid": "5.1",
                                           "CallerIDNum": "<unknown>", "Exten": "101", "Channel": "PJSIP/trunk-1"})
    grouping.on_ami_event(store, {"Event": "Hangup", "Uniqueid": "5.1", "Cause-txt": "Normal Clearing"})
    grouping.on_ami_event(store, {"Event": "DialBegin", "Uniqueid": "5.2"})
    rows = store._rows("SELECT * FROM call_legs")
    assert len(rows) == 1 and rows[0]["callerid_num"] is None and rows[0]["cause"] == "Normal Clearing"


def test_ambiguous_leg_is_never_guessed():
    job = {"call_direction": "inbound", "remote_number": "+14105550142", "extension": "101"}
    legs = [{"linkedid": "a", "callerid_num": "4435550000", "exten": "105"},
            {"linkedid": "b", "callerid_num": "4435550001", "exten": "106"}]
    assert grouping.pick_leg(job, legs) is None
    legs[1]["callerid_num"] = "4105550142"
    assert grouping.pick_leg(job, legs)["linkedid"] == "b"


def test_a_lone_unrelated_leg_is_not_joined():
    job = {"call_direction": "inbound", "remote_number": "+14105550142", "extension": "101"}
    assert grouping.pick_leg(job, [{"linkedid": "x", "callerid_num": "4435550199", "exten": "105"}]) is None
    assert grouping.pick_leg(job, [{"linkedid": "y", "callerid_num": "+14105550142", "exten": "s"}])["linkedid"] == "y"


# ---- retention and import ---------------------------------------------------------


async def test_old_transcripts_are_removed_and_not_redone(settings, cfg, store, script):
    svc = make_service(settings, cfg, store, script, FakeClaude([SUMMARY]), lambda r: httpx.Response(200, json=DG_BODY))
    f = queue_recording(cfg, store, "auto-{t}-+14105550142-101.wav", datetime.now(timezone.utc) - timedelta(days=40))
    await svc.transcribe_once()
    await svc.summarize_once()
    assert store.delete_older_than(30) == 1
    job = store.jobs_by_paths([str(f)])[str(f)]
    assert job["state"] == "skipped" and job["transcript_text"] is None
    assert store.list_calls() == [] and store.search_ids("vomiting") == []
    scan(store, cfg, TZ, [month_dir(cfg).name], BACKFILL, 1)
    assert store.claim_next() is None


def test_backfill_never_sends_what_retention_would_delete(cfg, store):
    old = write_wav(month_dir(cfg) / f"auto-{epoch(datetime.now(timezone.utc) - timedelta(days=40))}-+14105550142-101.wav")
    new = write_wav(month_dir(cfg) / f"auto-{epoch(datetime.now(timezone.utc) - timedelta(days=2))}-+14105550143-101.wav")
    for p in (old, new):
        age(p, 2 * 86400)
    scan(store, cfg, TZ, [month_dir(cfg).name], BACKFILL, 1, keep_days=30)
    jobs = store.jobs_by_paths([str(old), str(new)])
    assert jobs[str(old)]["state"] == "skipped" and "keep_call_records_days" in jobs[str(old)]["last_error"]
    assert jobs[str(new)]["state"] == "stable"


def test_import_old_call_log(tmp_path, store):
    old = tmp_path / "transcripts.db"
    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    (tdir / "7.txt").write_text("Hello, Cozy Cats. Miso needs a refill of Cerenia.")
    db = sqlite3.connect(old)
    db.executescript("""
        CREATE TABLE jobs (id INTEGER PRIMARY KEY, source_path TEXT, source_filename TEXT, remote_number TEXT,
          call_direction TEXT, extension TEXT, call_started_at TEXT, duration_seconds REAL, first_seen_at TEXT,
          stable_at TEXT, state TEXT, transcript_path TEXT, transcript_engine TEXT, transcript_model TEXT,
          linkedid TEXT, priority INTEGER);
        CREATE VIRTUAL TABLE transcripts_fts USING fts5(job_id UNINDEXED, transcript_text);
    """)
    rows = [(7, "/mnt/nas/recordings/2026-11/auto-1-+14105550142-101.wav", "auto-1-+14105550142-101.wav",
             "+14105550142", "inbound", "101", "2026-11-03T15:00:00Z", 61.0, "2026-11-03T15:02:00Z",
             "2026-11-03T15:03:00Z", "done", "/data/transcripts/7.txt", "faster-whisper", "distil-large-v3", None, 1),
            (8, "/mnt/nas/recordings/2026-11/auto-2-+1-101.wav", "auto-2-+1-101.wav", None, None, None, None, None,
             "2026-11-03T15:02:00Z", None, "failed", None, None, None, None, 1)]
    db.executemany("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    db.commit()
    db.close()
    counts = import_old(store, old, recordings="/mnt/recordings", transcripts=str(tdir))
    assert counts == {"imported": 1, "already_there": 0, "no_transcript": 0}
    job = store.jobs_by_paths(["/mnt/recordings/2026-11/auto-1-+14105550142-101.wav"])
    (j,) = job.values()
    assert j["state"] == "done" and j["needs_summary"] == 0 and j["transcript_engine"] == "faster-whisper"
    assert store.search_ids("Cerenia") == [j["id"]]
    assert import_old(store, old, recordings="/mnt/recordings", transcripts=str(tdir))["already_there"] == 1
    from vetagent.web.staffcalls import StaffCall

    imported = StaffCall(f"job-{j['id']}", store.members(f"job-{j['id']}"), None, TZ)
    assert imported.status == "no_summary" and imported.summary == "(no summary)"  # not "coming" forever


# ---- portal ------------------------------------------------------------------------


@pytest.fixture
async def portal(settings, cfg, store, script, tmp_path):
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    svc = make_service(settings, cfg, store, script, FakeClaude([SUMMARY]), lambda r: httpx.Response(200, json=DG_BODY))
    f = queue_recording(cfg, store, "auto-{t}-+14105550142-101.wav")
    await svc.transcribe_once()
    await svc.summarize_once()
    folder = settings.resolve(settings.call_log_dir)
    folder.mkdir(parents=True, exist_ok=True)
    started = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat()
    (folder / "20261218T150000_4105550142.json").write_text(json.dumps({
        "started_at": started, "ended_at": started, "caller_number": "4105550142", "urgency": "same_day",
        "summary": "Agent triage: Biscuit vomiting", "outcome": "transferred to staff", "requests": [], "red_flags": []}))
    client = TestClient(create_app(settings, TZ, calllog=svc))
    job = store.jobs_by_paths([str(f)])[str(f)]
    return client, job


async def test_staff_calls_sit_in_the_calls_list(portal):
    client, job = portal
    page = client.get("/").text
    assert "Dana called about Biscuit vomiting" in page and "Agent triage: Biscuit vomiting" in page
    assert "Answered by staff" in page and "Transferred from AI agent" in page and "Follow-up needed" in page
    assert f'href="/staff/job-{job["id"]}"' in page
    staff_only = client.get("/", params={"outcome": "staff"}).text
    assert "Dana called" in staff_only and "Agent triage" not in staff_only
    agent_only = client.get("/", params={"outcome": "agent"}).text
    assert "Dana called" not in agent_only and "Agent triage" in agent_only
    assert "Dana called" in client.get("/", params={"q": "vomiting since"}).text
    assert "Dana called" not in client.get("/", params={"q": "lily"}).text


async def test_outgoing_calls_are_labelled(settings, cfg, store, script, tmp_path):
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    svc = make_service(settings, cfg, store, script, FakeClaude([SUMMARY]), lambda r: httpx.Response(200, json=DG_BODY))
    queue_recording(cfg, store, "auto-{t}-105-4435550199.wav")
    await svc.transcribe_once()
    await svc.summarize_once()
    client = TestClient(create_app(settings, TZ, calllog=svc))
    page = client.get("/").text
    assert "Outgoing call by staff" in page and "(443) 555-0199" in page and "Answered by staff" not in page
    assert "Dana called" in client.get("/", params={"q": "4435550199"}).text


async def test_reports_count_staff_and_outgoing_calls(portal):
    client, job = portal
    page = client.get("/reports").text
    assert "All phone calls" in page and "All calls per day" in page
    assert "answered by staff (1 transferred by the agent)" in page and "outgoing calls by staff" in page


async def test_staff_call_page_audio_and_queue(portal, store):
    client, job = portal
    page = client.get(f"/staff/job-{job['id']}")
    assert page.status_code == 200 and "Call back with lab results tomorrow" in page.text
    assert "Speaker 1" in page.text and "see what the caller told the agent first" in page.text
    audio = client.get(f"/staff/jobs/{job['id']}/audio")
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
    assert client.get("/staff/job-99999").status_code == 404
    assert client.get("/staff/../../etc").status_code == 404
    store._write("UPDATE jobs SET source_path='/etc/passwd' WHERE id=?", (job["id"],))
    assert client.get(f"/staff/jobs/{job['id']}/audio").status_code == 404  # only files under the NAS folder
    assert "Nothing waiting" in client.get("/staff/pending").text
    store.mark_failed(job["id"], "Deepgram answered 401")
    q = client.get("/staff/pending").text
    assert "Deepgram answered 401" in q and "Try again" in q
    assert client.post(f"/staff/jobs/{job['id']}/requeue", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    r = client.post(f"/staff/jobs/{job['id']}/requeue", follow_redirects=False)
    assert r.status_code == 303 and store.job(job["id"])["state"] == "stable"


def test_portal_without_staff_calls_is_unchanged(settings, tmp_path):
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    client = TestClient(create_app(settings, TZ))
    page = client.get("/").text
    assert "Answered by staff" not in page and "transcription queue" not in page
    assert client.get("/staff/pending").status_code == 404
