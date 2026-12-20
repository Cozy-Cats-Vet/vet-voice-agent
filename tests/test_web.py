"""Call-records page: list, filters, detail, actions, and safe handling of what callers said."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from vetagent.web.app import create_app
from vetagent.web.store import CallStore, describe_actions

from .conftest import message, text_block, tool_block
from .test_session import make_session, say

TZ = ZoneInfo("America/New_York")


def write_log(folder, name, **data):
    folder.mkdir(parents=True, exist_ok=True)
    base = {"started_at": "2026-12-17T15:04:05+00:00", "ended_at": "2026-12-17T15:06:00+00:00",
            "caller_number": "4105550142", "urgency": "routine", "reason": "appointment",
            "summary": "", "outcome": "", "requests": [], "red_flags": []}
    base.update(data)
    (folder / f"{name}.json").write_text(json.dumps(base))


@pytest.fixture
def web_settings(settings, tmp_path):
    settings.web.page_size = 2
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    return settings


@pytest.fixture
def folder(web_settings):
    return web_settings.resolve(web_settings.call_log_dir)


@pytest.fixture
def client(web_settings):
    return TestClient(create_app(web_settings, TZ))


def test_no_sign_in_and_security_headers(client, folder):
    write_log(folder, "20261217T150405_4105550142", summary="Wellness exam for Biscuit")
    ok = client.get("/")
    assert ok.status_code == 200 and "Wellness exam for Biscuit" in ok.text
    assert ok.headers["cache-control"] == "no-store"
    assert ok.headers["x-frame-options"] == "DENY"
    assert "script-src 'none'" in ok.headers["content-security-policy"]
    assert client.get("/static/style.css").status_code == 200


async def test_real_call_log_renders(web_settings, script, pims, fake_claude_factory, folder):
    """A log written by an actual (faked-speech) call shows its summary, actions and transcript."""
    claude = fake_claude_factory([
        message(text_block("Great, Dana. Is this for Biscuit or Miso?")),
        message(text_block("Got it. I'll pass that along."),
                tool_block("request_appointment", {
                    "patient_name": "Biscuit", "species": "cat", "patient_id": "P2001",
                    "visit_type": "wellness exam", "urgency": "routine",
                    "preferred_times": "Tuesday mornings", "notes": "annual exam and vaccines"})),
        message(text_block("Thanks for calling!"),
                tool_block("end_call", {"flow": "appointment", "urgency": "routine",
                                        "summary": "Dana requested a wellness exam for Biscuit, Tuesday mornings.",
                                        "answers": [], "outcome": "appointment requested"}, id="tu_2")),
    ])
    session, stt, tts, control = make_session(web_settings, script, pims, claude)
    await session.start()
    await say(stt, "Yes, I need to book a checkup for Biscuit")
    await say(stt, "Tuesday mornings please")
    await asyncio.wait_for(session.wait_finished(), timeout=5)

    [log] = folder.glob("*.json")
    client = TestClient(create_app(web_settings, TZ))
    index = client.get("/").text
    assert "Dana requested a wellness exam for Biscuit" in index
    assert "(410) 555-0142" in index and "Dana Morales" in index and "Appointment request" in index

    page = client.get(f"/calls/{log.stem}")
    assert page.status_code == 200
    text = page.text
    assert "Looked up client records" in text or "Appointment request for staff" in text
    assert "Appointment request for staff" in text and "Tuesday mornings" in text
    assert "Agent ended the call" in text
    assert "I need to book a checkup for Biscuit" in text  # transcript
    assert "Recording" not in text  # no audio file, no link configured

    raw = client.get(f"/calls/{log.stem}/json")
    assert raw.json()["outcome"] == "appointment requested"


def test_filters_search_and_paging(client, folder):
    write_log(folder, "20261217T150405_4105550142", summary="Wellness exam for Biscuit", outcome="appointment requested")
    write_log(folder, "20261217T160000_4435550199", started_at="2026-12-17T16:00:00+00:00",
              caller_number="4435550199", urgency="emergency", red_flags=["toxin"],
              summary="Cat chewed a lily", outcome="transferred to staff")
    write_log(folder, "20261218T140000_unknown", started_at="2026-12-18T14:00:00+00:00", caller_number="",
              urgency="same_day", summary="Vomiting since morning", outcome="caller hung up")

    def rows(**q):
        return client.get("/", params=q).text

    first = rows()
    assert "3 calls" in first and "page 1 of 2" in first
    assert "Vomiting since morning" in first and "Cat chewed a lily" in first  # newest first
    assert "Wellness exam" in rows(page="2") and "Wellness exam" not in first
    assert "Older" in first and "page=2" in first
    assert "Wellness exam" in rows(page="99")  # clamped to the last page
    assert "Cat chewed a lily" in rows(urgency="emergency") and "Vomiting" not in rows(urgency="emergency")
    assert "Vomiting" in rows(outcome="hung up") and "1 call<" in rows(outcome="hung up")
    assert "Cat chewed a lily" in rows(outcome="transferred")
    assert "Cat chewed a lily" in rows(q="443-555") and "Wellness" not in rows(q="443-555")
    assert "Wellness exam" in rows(q="biscuit")
    assert "Vomiting" in rows(**{"from": "2026-12-18"}) and "lily" not in rows(**{"from": "2026-12-18"})
    assert "Vomiting" not in rows(to="2026-12-17")
    assert "3 calls" in rows(urgency="bogus", **{"from": "not-a-date"})  # bad filters are ignored
    assert "No calls match" in rows(q="zebra")


def test_caller_words_are_escaped(client, folder):
    evil = "<script>alert(1)</script><img src=x onerror=alert(2)>"
    write_log(folder, "20261217T150405_4105550142", summary=evil,
              transcript_lines=[{"at_s": 1.2, "speaker": "caller", "text": evil}],
              actions=[{"at_s": 3, "kind": "tool", "tool": "take_message",
                        "args": {"topic": evil, "message": evil, "urgency": "routine"}, "result": "ok"}])
    for path in ("/", "/calls/20261217T150405_4105550142"):
        html = client.get(path).text
        assert "<script>alert" not in html and "<img src=x" not in html
        assert "&lt;script&gt;" in html


def test_unknown_and_unsafe_names(client, folder, tmp_path):
    (tmp_path / "secret.json").write_text("{}")
    write_log(folder, "20261217T150405_4105550142")
    for path in ("/calls/..%2Fsecret", "/calls/../secret", "/calls/20261217T150405_4105550142.json",
                 "/calls/20991231T000000_1", "/calls/20261217T150405_4105550142/audio"):
        r = client.get(path)
        assert r.status_code == 404, path


def test_audio_and_recording_link(web_settings, folder):
    web_settings.web.recording_link = "https://pbx.example/recordings?callid={call_ref}&day={date}&from={caller_number}"
    write_log(folder, "20261217T150405_4105550142", call_ref="abc 123@pbx")
    (folder / "20261217T150405_4105550142.wav").write_bytes(b"RIFF0000WAVE")
    client = TestClient(create_app(web_settings, TZ))
    page = client.get("/calls/20261217T150405_4105550142").text
    assert "callid=abc%20123%40pbx&amp;day=2026-12-17&amp;from=4105550142" in page
    assert 'src="/calls/20261217T150405_4105550142/audio"' in page
    audio = client.get("/calls/20261217T150405_4105550142/audio")
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"


def test_times_shown_in_clinic_timezone(folder):
    write_log(folder, "20261217T150405_4105550142")  # 15:04 UTC
    [rec] = CallStore(folder, TZ).all()
    assert rec.started.strftime("%H:%M") == "10:04"
    assert rec.duration == "1:55"


def test_describe_actions_covers_each_kind():
    data = {
        "requests": [{"type": "booking", "start": "2026-12-22T09:30:00-05:00", "patient_name": "Miso",
                      "visit_type": "wellness", "urgency": "routine"}],
        "actions": [
            {"at_s": 2, "kind": "caller_id_change", "old": "6000", "new": "4105550142", "source": "P-Asserted-Identity"},
            {"at_s": 5, "kind": "keypad", "digits": "4435550199"},
            {"at_s": 8, "kind": "red_flag", "flag": "toxin", "matched": "ate a lily"},
            {"at_s": 8.4, "kind": "emergency_response", "action": "transfer", "clinic_open": True},
            {"at_s": 9, "kind": "transfer", "ok": False, "reason": "emergency", "urgency": "emergency"},
            {"at_s": 20, "kind": "tool", "tool": "request_slot", "args": {"start": "2026-12-22T09:30:00-05:00"}, "result": "ok"},
            {"at_s": 30, "kind": "tool", "tool": "take_message", "refused": True, "args": {},
             "result": "Read the number back first: ..."},
            {"at_s": 40, "kind": "tool", "tool": "request_appointment",
             "args": {"patient_name": "Luna", "species": "cat", "visit_type": "new patient exam", "urgency": "routine",
                      "new_client": True, "callback_number": "4435550199", "callback_confirmed": True}, "result": "ok"},
        ],
    }
    acts = describe_actions(data)
    titles = [a.title for a in acts]
    assert titles[0].startswith("Caller ID changed") and "6000 → 4105550142" in acts[0].details[0]
    assert titles[1] == "Caller keyed in 4435550199"
    assert acts[2].tone == "danger" and "ate a lily" in acts[2].details[0]
    assert titles[4] == "Transfer did not go through" and acts[4].tone == "warn"
    assert "Tuesday, December 22 at 9:30 AM" in acts[5].details[0] and "Pet: Miso" in acts[5].details
    assert titles[6].startswith("Not done") and acts[6].tone == "muted"
    assert "Callback: (443) 555-0199 (confirmed with caller)" in acts[7].details
    assert any("New client" in d for d in acts[7].details)
    assert [a.at for a in acts][:3] == ["0:02", "0:05", "0:08"]


def test_older_logs_without_actions(folder):
    write_log(folder, "20261217T150405_4105550142", transcript="caller: hello\nagent: hi there",
              requests=[{"type": "message", "topic": "refill", "message": "Needs gabapentin", "urgency": "routine"}])
    [rec] = CallStore(folder, TZ).all()
    assert [a.title for a in rec.actions()] == ["Message for staff"]
    assert rec.transcript()[1] == {"at": "", "speaker": "agent", "text": "hi there"}


def test_broken_files_are_skipped(client, folder):
    write_log(folder, "20261217T150405_4105550142", summary="Good one")
    (folder / "20261217T160000_4435550199.json").write_text("{not json")
    (folder / "notes.json").write_text("{}")
    r = client.get("/")
    assert r.status_code == 200 and "1 call<" in r.text and "Good one" in r.text


# ---- messages inbox ---------------------------------------------------------------

from vetagent.script import Mailbox, Messages  # noqa: E402

MAILBOXES = Messages(mailboxes=[Mailbox(id="front_desk", name="Front desk"), Mailbox(id="medical", name="Medical team")])


@pytest.fixture
def inbox_client(web_settings, folder):
    write_log(folder, "20261217T150405_4105550142", client={"id": "C1", "name": "Dana Morales"}, requests=[
        {"type": "message", "topic": "Thyroid results", "mailbox": "medical", "urgency": "routine",
         "message": "Asks about Miso's results.", "verbatim": "Hi it's Dana <b>about Miso</b>",
         "callback_number": "4105550142", "callback_confirmed": True, "audio": "20261217T150405_4105550142_msg1.wav"},
        {"type": "appointment", "patient_name": "Biscuit", "visit_type": "wellness exam", "urgency": "routine",
         "preferred_times": "Tuesday mornings", "notes": "annual"},
    ])
    (folder / "20261217T150405_4105550142_msg1.wav").write_bytes(b"RIFF0000WAVE")
    write_log(folder, "20261218T020000_4435550199", started_at="2026-12-18T02:00:00+00:00", caller_number="4435550199",
              urgency="same_day", requests=[
                  {"type": "message", "topic": "Vomiting overnight", "mailbox": "front_desk", "urgency": "same_day",
                   "message": "Cat vomited three times.", "saved_on_hangup": True, "verbatim": "she threw up"}])
    write_log(folder, "20261218T030000_unknown", started_at="2026-12-18T03:00:00+00:00", caller_number="", requests=[
        {"type": "unfinished", "topic": "Call ended before a message was taken", "message": "hi I need my records"}])
    write_log(folder, "20261218T040000_4105550142", started_at="2026-12-18T04:00:00+00:00", requests=[])
    web_settings.web.page_size = 50
    return TestClient(create_app(web_settings, TZ, MAILBOXES))


def test_inbox_lists_unread_urgent_first(inbox_client):
    html = inbox_client.get("/messages").text
    assert "4 unread items" in html
    order = [html.find(t) for t in ("Vomiting overnight", "Call ended before", "Thyroid results", "Wellness exam for Biscuit")]
    assert -1 not in order and order == sorted(order), order  # same-day first, then newest
    assert 'class="count-badge urgent"' in html and ">4</span>" in html
    assert "Medical team" in html and "Voice message" in html and "Appointment request" in html
    assert "In their words:" in html and "&lt;b&gt;about Miso&lt;/b&gt;" in html
    assert 'src="/calls/20261217T150405_4105550142/messages/0/audio"' in html
    assert "hung up while leaving this message" in html and "This is everything they said" in html
    assert "(410) 555-0142" in html and "(confirmed)" in html


def test_mark_read_and_unread(inbox_client):
    r = inbox_client.post("/messages/mark", data={"id": "20261218T020000_4435550199-0", "state": "read",
                                                   "next": "/messages"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/messages"
    unread = inbox_client.get("/messages").text
    assert "Vomiting overnight" not in unread and "3 unread items" in unread
    assert 'class="count-badge "' in unread  # nothing urgent left unread
    everything = inbox_client.get("/messages", params={"view": "all"}).text
    assert "Vomiting overnight" in everything and "Mark unread" in everything

    inbox_client.post("/messages/mark", data={"id": "20261218T020000_4435550199-0", "state": "unread"})
    assert "Vomiting overnight" in inbox_client.get("/messages").text

    ids = ["20261217T150405_4105550142-0", "20261217T150405_4105550142-1", "20261218T030000_unknown-0"]
    inbox_client.post("/messages/mark", data={"id": ids, "state": "read", "next": "/messages?view=all"})
    assert "1 unread item" in inbox_client.get("/messages").text


def test_mark_rejects_bad_input(inbox_client):
    assert inbox_client.post("/messages/mark", data={"id": "../x", "state": "read"}).status_code == 400
    assert inbox_client.post("/messages/mark", data={"id": "20261218T020000_4435550199-0", "state": "x"}).status_code == 400
    assert inbox_client.get("/messages/mark").status_code == 405
    r = inbox_client.post("/messages/mark", data={"id": "20261218T020000_4435550199-0", "state": "read",
                                                   "next": "https://evil.example/"}, follow_redirects=False)
    assert r.headers["location"] == "/messages"
    r = inbox_client.post("/messages/mark", data={"id": "20261218T020000_4435550199-0", "state": "read",
                                                   "next": "//evil.example/"}, follow_redirects=False)
    assert r.headers["location"] == "/messages"


def test_mark_refuses_other_sites(inbox_client):
    data = {"id": "20261218T020000_4435550199-0", "state": "read"}
    assert inbox_client.post("/messages/mark", data=data, headers={"Origin": "https://evil.example"}).status_code == 403
    assert inbox_client.post("/messages/mark", data=data, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert "4 unread" in inbox_client.get("/messages").text
    ok = inbox_client.post("/messages/mark", data=data, headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"})
    assert ok.status_code == 200 and "3 unread" in inbox_client.get("/messages").text
    proxied = {"id": "20261217T150405_4105550142-0", "state": "read"}
    r = inbox_client.post("/messages/mark", data=proxied,
                          headers={"Origin": "https://calls.clinic.example", "X-Forwarded-Host": "calls.clinic.example"})
    assert r.status_code == 200


def test_inbox_filters(inbox_client):
    def get(**q):
        return inbox_client.get("/messages", params=q).text
    assert "Thyroid results" in get(mailbox="medical") and "Vomiting" not in get(mailbox="medical")
    # Appointment requests and unfinished calls go to the default mailbox.
    assert "Wellness exam" in get(mailbox="front_desk") and "Call ended before" in get(mailbox="front_desk")
    assert "Call ended before" in get(kind="unfinished") and "Thyroid" not in get(kind="unfinished")
    assert "Vomiting" in get(urgency="same_day") and "1 unread item" in get(urgency="same_day")
    assert "Thyroid" in get(q="miso") and "Vomiting" not in get(q="miso")
    assert "4 unread items" in get(mailbox="bogus", kind="bogus")


def test_message_audio_route(inbox_client, folder):
    r = inbox_client.get("/calls/20261217T150405_4105550142/messages/0/audio")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav"
    for bad in ("/calls/20261217T150405_4105550142/messages/1/audio", "/calls/20261217T150405_4105550142/messages/9/audio",
                "/calls/20261218T020000_4435550199/messages/0/audio"):
        assert inbox_client.get(bad).status_code == 404, bad


def test_audio_name_must_belong_to_the_call(web_settings, folder):
    (folder.parent / "secret.wav").write_bytes(b"x") if folder.exists() else None
    write_log(folder, "20261217T150405_4105550142", requests=[
        {"type": "message", "topic": "t", "message": "m", "audio": "../secret.wav"},
        {"type": "message", "topic": "t", "message": "m", "audio": "20261218T030000_unknown_msg1.wav"}])
    (folder / "20261218T030000_unknown_msg1.wav").write_bytes(b"RIFF")
    c = TestClient(create_app(web_settings, TZ, MAILBOXES))
    assert c.get("/calls/20261217T150405_4105550142/messages/0/audio").status_code == 404
    assert c.get("/calls/20261217T150405_4105550142/messages/1/audio").status_code == 404


def test_calls_list_and_detail_show_unread(inbox_client):
    html = inbox_client.get("/").text
    assert "2 unread messages" in html and "1 unread message<" in html
    detail = inbox_client.get("/calls/20261217T150405_4105550142").text
    assert "Messages and requests from this call" in detail and "Mark read" in detail
    assert 'name="next" value="/calls/20261217T150405_4105550142"' in detail
    inbox_client.post("/messages/mark", data={"id": ["20261217T150405_4105550142-0", "20261217T150405_4105550142-1"],
                                              "state": "read"})
    assert "unread message" not in inbox_client.get("/").text.split("Thu Dec 17")[1]
    assert "Mark unread" in inbox_client.get("/calls/20261217T150405_4105550142").text


def test_tagged_names_and_host_check(web_settings, folder):
    # Records now carry a short Call-ID tag, so two calls in the same second don't overwrite each other.
    write_log(folder, "20261217T150405_4105550142_a1b2c3", summary="First call",
              requests=[{"type": "message", "topic": "Food", "message": "Call back", "mailbox": "front_desk"}])
    write_log(folder, "20261217T150405_4105550142_d4e5f6", summary="Second call")
    client = TestClient(create_app(web_settings, TZ))
    page = client.get("/")
    assert "First call" in page.text and "Second call" in page.text
    assert client.get("/calls/20261217T150405_4105550142_a1b2c3").status_code == 200
    r = client.post("/messages/mark", data={"id": "20261217T150405_4105550142_a1b2c3-0", "state": "read"},
                    follow_redirects=False)
    assert r.status_code == 303
    web_settings.web.allowed_hosts = ["calls.clinic.example"]
    strict = TestClient(create_app(web_settings, TZ), base_url="http://calls.clinic.example")
    assert strict.get("/").status_code == 200
    assert TestClient(create_app(web_settings, TZ), base_url="http://evil.example").get("/").status_code == 400


def test_empty_allowed_hosts_warns(web_settings, caplog):
    """The page changes things (script, corrections, read marks) and has no sign-in, so an empty host list is
    warned about whatever else is on, not only with call pop or staff calls."""
    with caplog.at_level("WARNING", logger="vetagent.web"):
        create_app(web_settings, TZ)
    assert "web.allowed_hosts is empty" in caplog.text
    caplog.clear()
    web_settings.web.allowed_hosts = ["calls.clinic.example"]
    with caplog.at_level("WARNING", logger="vetagent.web"):
        create_app(web_settings, TZ)
    assert "allowed_hosts" not in caplog.text


def test_mark_refuses_oversized_body_before_reading(client):
    r = client.post("/messages/mark", content=b"id=x", headers={"content-length": "999999",
                    "content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413


def test_portal_removes_old_call_records_overnight(web_settings, folder, monkeypatch):
    from vetagent import retention

    waits = iter([0.0])  # "it's prune_at now", then wait a day
    monkeypatch.setattr(retention, "seconds_until", lambda at, now: next(waits, 86400.0))
    web_settings.keep_call_records_days = 30
    folder.mkdir(parents=True, exist_ok=True)
    old = (datetime.now(timezone.utc) - timedelta(days=40)).strftime("%Y%m%dT%H%M%S") + "_4105550142_ab12cd"
    for ext in (".json", ".mp3", "_msg1.wav"):
        (folder / f"{old}{ext}").write_text("{}")
    with TestClient(create_app(web_settings, TZ)):
        deadline = time.monotonic() + 5
        while any(folder.glob(f"{old}*")) and time.monotonic() < deadline:
            time.sleep(0.05)
    assert not any(folder.glob(f"{old}*"))
