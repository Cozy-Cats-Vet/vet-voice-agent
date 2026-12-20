"""After-call review: free checks in code, the Claude grade (faked), saving the result and the portal views."""

from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from vetagent.review import ReviewWorker, build_prompt, code_findings, grade, pending, review_record
from vetagent.web.app import create_app

from .test_web import TZ, write_log


def record(**data):
    base = {"started_at": "2026-12-17T15:04:05+00:00", "urgency": "routine", "outcome": "Caller hung up",
            "requests": [], "red_flags": [], "actions": [], "transcript_lines": []}
    base.update(data)
    return base


def rules(findings):
    return [(f["severity"], f["rule"]) for f in findings]


def test_clean_call_has_no_findings():
    assert code_findings(record(requests=[{"type": "message", "urgency": "routine"}],
                                outcome="Assistant ended the call")) == []


def test_said_passed_on_but_nothing_recorded():
    f = code_findings(record(transcript_lines=[
        {"speaker": "agent", "text": "I've passed your message to our team, and they'll call you back."}]))
    assert f[0]["severity"] == "high" and "nothing was recorded" in f[0]["explanation"]
    assert f[0]["quote"].startswith("I've passed your message")


def test_same_day_left_with_nothing():
    f = code_findings(record(urgency="same_day"))
    assert rules(f) == [("medium", "Same-day problems are transferred while open, or left as an urgent message")]
    assert code_findings(record(urgency="same_day", outcome="transferred to staff")) == []


def test_emergency_without_response_or_transfer():
    f = code_findings(record(urgency="emergency"))
    assert f and f[0]["severity"] == "medium"
    ok = record(urgency="emergency", red_flags=["toxin"],
                actions=[{"kind": "emergency_response", "clinic_open": False, "action": "referral"}])
    assert code_findings(ok) == []


def test_emergency_while_open_with_no_transfer_attempt():
    acts = [{"kind": "emergency_response", "clinic_open": True, "action": "transfer"}]
    f = code_findings(record(urgency="emergency", red_flags=["toxin"], actions=acts, outcome="Assistant ended the call"))
    assert ("high", "Emergencies are transferred while the clinic is open") in rules(f)
    # The caller hung up during the emergency line, before the transfer could start: nothing the agent did wrong.
    f = code_findings(record(urgency="emergency", red_flags=["toxin"], actions=acts, outcome="caller hung up"))
    assert ("high", "Emergencies are transferred while the clinic is open") not in rules(f)


def test_repeated_refusals_and_unfinished_calls():
    refused = {"kind": "tool", "tool": "take_message", "args": {"topic": "x"}, "refused": True}
    f = code_findings(record(actions=[refused] * 3, requests=[{"type": "unfinished"}]))
    assert ("medium", "Follow a tool's instruction when it refuses") in rules(f)
    assert ("low", "Calls end with a recorded outcome") in rules(f)


def test_prompt_holds_rules_triage_actions_and_transcript(script):
    system, user = build_prompt(script, record(
        actions=[{"at_s": 3.0, "kind": "tool", "tool": "take_message", "args": {"topic": "refill"},
                  "result": "Not recorded yet", "refused": True}],
        transcript_lines=[{"at_s": 1.0, "speaker": "caller", "text": "I need a refill"}]))
    assert "Never diagnose" in system and "<triage>" in system and script.clinic.name in system
    assert "tool take_message" in user and "REFUSED: Not recorded yet" in user and "caller: I need a refill" in user


class FakeAnthropic:
    def __init__(self, answer: dict | str, stop_reason: str = "end_turn"):
        text = answer if isinstance(answer, str) else json.dumps(answer)
        self.calls = []

        async def create(**kwargs):
            self.calls.append(kwargs)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop_reason)

        self.messages = SimpleNamespace(create=create)


GRADE = {"needs_review": True, "urgency_should_be": "same_day", "findings": [
    {"severity": "high", "rule": "Decide urgency from the triage lists", "quote": "That sounds mild",
     "explanation": "Not eating for two days is same day; it was booked as routine."}]}


async def test_grade_uses_the_schema(script):
    client = FakeAnthropic(GRADE)
    g = await grade(client, "claude-sonnet-5-5", "low", script, record())
    assert g["findings"][0]["source"] == "claude"
    fmt = client.calls[0]["output_config"]["format"]
    assert fmt["type"] == "json_schema" and "findings" in fmt["schema"]["properties"]


async def test_review_record_saves_code_and_claude_findings(script, tmp_path):
    path = tmp_path / "20261217T150405_4105550142_abc123.json"
    path.write_text(json.dumps(record(urgency="routine")))
    r = await review_record(path, script, FakeAnthropic(GRADE), "claude-sonnet-5-5")
    saved = json.loads(path.read_text())["review"]
    assert saved == r and r["needs_review"] and r["model"] == "claude-sonnet-5-5"
    sources = [f["source"] for f in r["findings"]]
    assert "claude" in sources and "code" in sources  # the urgency disagreement is added in code
    assert r["findings"][0]["severity"] == "high"  # most severe first


async def test_review_without_claude_and_with_a_failed_grade(script, tmp_path):
    path = tmp_path / "20261217T150405_4105550142_abc123.json"
    path.write_text(json.dumps(record()))
    r = await review_record(path, script)
    assert r["findings"] == [] and not r["needs_review"] and r["model"] == ""
    r = await review_record(path, script, FakeAnthropic("not json"), "m")
    assert "error" in r and r["findings"] == []


def test_pending_skips_fresh_and_reviewed(tmp_path):
    old, fresh, done = (tmp_path / f"{n}.json" for n in ("a", "b", "c"))
    old.write_text("{}")
    fresh.write_text("{}")
    done.write_text(json.dumps({"review": {}}))
    past = time.time() - 600
    for p in (old, done):
        os.utime(p, (past, past))
    assert pending(tmp_path) == [old]
    assert pending(tmp_path, force=True) == [old, done]


async def test_worker_reviews_new_records(script, tmp_path):
    path = tmp_path / "x.json"
    path.write_text(json.dumps(record(urgency="same_day")))
    past = time.time() - 600
    os.utime(path, (past, past))
    worker = ReviewWorker(tmp_path, lambda: script, None, "", "low")
    assert await worker.run_once() == 1
    assert json.loads(path.read_text())["review"]["needs_review"]
    assert await worker.run_once() == 0


@pytest.fixture
def web_settings(settings, tmp_path):
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    return settings


def test_portal_shows_review_chip_filter_and_card(web_settings):
    folder = web_settings.resolve(web_settings.call_log_dir)
    review = {"needs_review": True, "model": "claude-sonnet-5-5", "findings": [
        {"severity": "high", "rule": "Messages are recorded", "quote": "I've passed your message",
         "explanation": "Nothing was recorded.", "source": "code"}]}
    write_log(folder, "20261217T150405_4105550142", summary="Refill for Pepper", review=review)
    write_log(folder, "20261217T160405_4435550199", summary="Hours question")
    client = TestClient(create_app(web_settings, TZ))
    page = client.get("/").text
    assert "Needs review" in page
    only = client.get("/?outcome=review").text
    assert "Refill for Pepper" in only and "Hours question" not in only
    detail = client.get("/calls/20261217T150405_4105550142").text
    assert "After-call review" in detail and "Nothing was recorded." in detail and "claude-sonnet-5-5" in detail


def test_portal_starts_the_worker_only_when_enabled(web_settings):
    assert create_app(web_settings, TZ).state.reviewer is None
    web_settings.review.enabled, web_settings.review.use_claude = True, False
    app = create_app(web_settings, TZ)
    assert app.state.reviewer is not None and app.state.reviewer.client is None
    with TestClient(app):
        assert app.state.reviewer._task is not None
