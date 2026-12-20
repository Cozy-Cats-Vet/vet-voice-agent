"""The second emergency check (Clef on Cloudflare): request shape, and how a call reacts to its verdicts."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from vetagent.clef import ClefChecker, ClefVerdict, build_questions, is_closing_line
from vetagent.config import ClefSettings

from .conftest import message, text_block, tool_block
from .test_session import finished, make_session, say

# Not in the phrase list on purpose, so only Clef can flag it.
QUIET_EMERGENCY = "He just seems really off and his tummy looks swollen and hard"


def clef_settings(**kw) -> ClefSettings:
    return ClefSettings(enabled=True, account_id="0" * 32, api_token="tok", **kw)


class FakeChecker:
    """Stands in for ClefChecker: a verdict (or exception) after a delay, and records what it was sent."""

    def __init__(self, verdict: ClefVerdict | Exception, delay_s: float = 0.0):
        self.verdict, self.delay_s, self.sent = verdict, delay_s, []

    async def check(self, transcript):
        self.sent.append(transcript)
        await asyncio.sleep(self.delay_s)
        if isinstance(self.verdict, Exception):
            raise self.verdict
        return self.verdict

    async def aclose(self): ...


def with_clef(settings, checker, **kw):
    settings.clef = clef_settings(**kw)
    return checker


async def test_checker_sends_transcript_and_triage_and_reads_envelope(script):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "result": {"model": "clef-flash", "answers": {
            "emergency": {"type": "noul", "noul": 0.93},
            "urgency": {"type": "choice", "choice": "emergency", "probabilities": {"emergency": 0.6}}}}})

    s = clef_settings(context_lines=2)
    checker = ClefChecker(s, script, client=httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                                               headers={"Authorization": "Bearer tok"}))
    v = await checker.check([("agent", "Hi"), ("caller", "My cat"), ("agent", "What's wrong?"), ("caller", "Blood in vomit")])
    assert v.p_emergency == 0.93 and v.urgency == "emergency" and v.is_emergency(0.7, True)
    assert seen["url"].endswith(f"/accounts/{'0' * 32}/ai/run/@cf/cloudflare/clef-flash")
    assert seen["auth"] == "Bearer tok"
    body = seen["body"]
    assert body["model"] == "clef-flash"
    assert body["state"] == "Agent: What's wrong?\nCaller: Blood in vomit"  # only the last context_lines
    assert body["questions"] == build_questions(script)
    assert script.triage.emergency[0] in body["questions"]["emergency"]["instructions"]


def test_verdict_threshold_and_urgency_choice():
    assert not ClefVerdict(0.65, "same_day", 100).is_emergency(0.7, True)
    assert ClefVerdict(0.65, "emergency", 100).is_emergency(0.7, True)
    assert not ClefVerdict(0.65, "emergency", 100).is_emergency(0.7, False)
    assert ClefVerdict(0.7, None, 100).is_emergency(0.7, False)


def test_off_unless_configured():
    assert not ClefChecker.usable(ClefSettings())
    assert not ClefChecker.usable(ClefSettings(enabled=True, account_id="x"))  # no token
    assert ClefChecker.usable(clef_settings())


async def test_flag_before_reply_replaces_it_with_emergency_transfer(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    checker = with_clef(settings, FakeChecker(ClefVerdict(0.95, "emergency", 150)))
    claude = fake_claude_factory([message(text_block("I'm sorry to hear that. When did this start?"))])
    session, stt, tts, control = make_session(settings, script, pims, claude, caller="4105559999")
    session.clef = checker
    await session.start()
    await say(stt, QUIET_EMERGENCY)
    await finished(session)

    assert not any("When did this start" in t for t in tts.spoken)  # Claude's reply was never spoken
    assert "connecting you" in tts.spoken[-1]
    assert control.transfers == ["sip:6000@pbx"]
    assert session.state.red_flags == ["clef"]
    assert session.state.urgency == "emergency"
    assert checker.sent[0][-1] == ("caller", QUIET_EMERGENCY)
    flagged = [a for a in session.state.actions if a["kind"] == "red_flag"][0]
    assert flagged["flag"] == "clef" and flagged["p_emergency"] == 0.95 and flagged["after_reply"] is False


async def test_no_flag_lets_the_call_go_on(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    checker = with_clef(settings, FakeChecker(ClefVerdict(0.05, "routine", 120)))
    claude = fake_claude_factory([message(text_block("Sure, which cat is the appointment for?"))])
    session, stt, tts, control = make_session(settings, script, pims, claude, caller="4105559999")
    session.clef = checker
    await session.start()
    await say(stt, "I'd like to book a checkup")
    await asyncio.sleep(0.1)

    assert "which cat is the appointment for" in tts.spoken[-1]
    assert not control.transfers and session.state.red_flags == []
    votes = [a for a in session.state.actions if a["kind"] == "clef_check"]
    assert votes and votes[-1]["p_emergency"] == 0.05 and votes[-1]["flagged"] is False  # kept for review
    await session.finish()


async def test_late_flag_after_reply_still_starts_emergency(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: False)
    checker = with_clef(settings, FakeChecker(ClefVerdict(0.9, "emergency", 900), delay_s=0.3), hold_reply_ms=50)
    claude = fake_claude_factory([
        message(text_block("I'm sorry. How long has he been like this?")),
        message(text_block("Please head there now."),
                tool_block("end_call", {"flow": "sick_or_injured", "urgency": "emergency", "summary": "Referred.",
                                        "answers": [], "outcome": "referred to emergency hospital"})),
    ])
    session, stt, tts, control = make_session(settings, script, pims, claude, caller="4105559999")
    session.clef = checker
    await session.start()
    await say(stt, QUIET_EMERGENCY)
    await asyncio.sleep(0.5)

    assert any("How long has he been like this" in t for t in tts.spoken)
    assert "Maryland Veterinary Emergency Center" in tts.spoken[-1]  # closed: the referral, read in fixed words
    assert session.state.red_flags == ["clef"] and not control.transfers
    flagged = [a for a in session.state.actions if a["kind"] == "red_flag"][0]
    assert flagged["after_reply"] is True
    msgs = session.engine.messages
    assert [m["role"] for m in msgs[-3:]] == ["assistant", "user", "assistant"]  # history still alternates
    assert "automatic emergency check" in msgs[-2]["content"]
    await say(stt, "Okay, thank you")
    await finished(session)


async def test_check_failure_is_logged_and_ignored(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    checker = with_clef(settings, FakeChecker(RuntimeError("HTTP 503")))
    claude = fake_claude_factory([message(text_block("Sure, which cat is it for?"))])
    session, stt, tts, control = make_session(settings, script, pims, claude, caller="4105559999")
    session.clef = checker
    await session.start()
    await say(stt, "I need a refill")
    await asyncio.sleep(0.1)

    assert "which cat is it for" in tts.spoken[-1]
    errors = [a for a in session.state.actions if a["kind"] == "clef_check"]
    assert len(errors) == 1 and "503" in errors[0]["error"]
    await session.finish()


async def test_phrase_list_still_wins_without_waiting_for_clef(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    checker = with_clef(settings, FakeChecker(ClefVerdict(0.0, "routine", 100), delay_s=5))
    claude = fake_claude_factory([])
    session, stt, tts, control = make_session(settings, script, pims, claude, caller="4105559999")
    session.clef = checker
    await session.start()
    await say(stt, "She threw up blood this morning")
    await finished(session)

    assert checker.sent == []  # the phrase list caught it first; Clef wasn't asked
    assert session.state.red_flags == ["gi_blood"] and control.transfers


def test_urgency_choice_vetoes_a_middling_score():
    # Live run, Dec 2026: "Biscuit has been throwing up since this morning" scored p=0.85 with urgency same_day.
    v = ClefVerdict(0.85, "same_day", 100)
    assert not v.is_emergency(0.7, True, 0.95)
    assert v.is_emergency(0.7, True, None)  # rule off: the old behaviour
    assert ClefVerdict(0.97, "same_day", 100).is_emergency(0.7, True, 0.95)
    assert ClefVerdict(0.85, None, 100).is_emergency(0.7, True, 0.95)  # no urgency answer: plain threshold
    assert ClefVerdict(0.5, "emergency", 100).is_emergency(0.7, True, 0.95)


def test_routine_urgency_needs_a_near_certain_score():
    # Live run, Dec 2026: "Are lilies poisonous to cats? I'm buying flowers for a friend" scored p=0.96, urgency routine.
    v = ClefVerdict(0.96, "routine", 100)
    assert not v.is_emergency(0.7, True, 0.95, 0.99)
    assert v.is_emergency(0.7, True, 0.95, None)  # no routine rule: falls back to the same_day one
    assert ClefVerdict(0.995, "routine", 100).is_emergency(0.7, True, 0.95, 0.99)
    assert ClefVerdict(0.96, "same_day", 100).is_emergency(0.7, True, 0.95, 0.99)  # same_day keeps 0.95
    assert ClefSettings().threshold_when_urgency_routine == 0.99


@pytest.mark.parametrize("line", [
    "No, that's all.", "No, that's all. Thank you.", "Okay, thank you. That's all.", "That's all, bye!",
    "No, that’s it, thank you so much", "No, I'm good for now, thanks", "Thanks, you too. Bye.",
])
def test_closing_lines(line):
    assert is_closing_line(line)


@pytest.mark.parametrize("line", [
    "No.", "Yes.", "Okay.", "No, nothing like that.", "Thanks, but she's not breathing right",
    "Thank you, my cat ate a lily", "No, he can't pee at all, that's all I know",
])
def test_not_closing_lines(line):
    # A bare yes or no can answer a triage question ("Is he able to pee?"), so it is still checked.
    assert not is_closing_line(line)


async def test_goodbye_line_is_not_sent_to_clef(settings, script, pims, fake_claude_factory, monkeypatch):
    # Live run, Dec 2026: Clef flagged "No, that's all." at the end of a same-day call.
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    checker = with_clef(settings, FakeChecker(ClefVerdict(0.99, "emergency", 100)))
    claude = fake_claude_factory([message(text_block("Thanks for calling. Take care!"))])
    session, stt, tts, control = make_session(settings, script, pims, claude, caller="4105559999")
    session.clef = checker
    await session.start()
    await say(stt, "No, that's all. Thank you.")
    await asyncio.sleep(0.1)

    assert checker.sent == []
    assert not control.transfers and session.state.red_flags == []
    assert "Take care" in tts.spoken[-1]
    await session.finish()
