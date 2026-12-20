"""When the assistant can't go on (API down, or it declines), and when a transfer fails: fixed lines only."""

from __future__ import annotations

import asyncio

import anthropic
import httpx
import pytest

from vetagent.script import EmergencyHospital

from .conftest import message, text_block, tool_block
from .test_messages import saved_log
from .test_session import FakeSink, finished, make_session, say


def api_down():
    return anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))


@pytest.fixture
def quick(script):
    script.messages.end_silence_s = 0.15
    script.messages.no_speech_s = 0.2
    return script


def clinic(monkeypatch, script, open_now):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: open_now)


async def test_refusal_while_open_transfers(settings, script, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, script, True)
    claude = fake_claude_factory([message(stop_reason="refusal")])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await say(stt, "something odd")
    await finished(session)
    assert control.transfers and tts.spoken[-1] == script.fallbacks.cant_help_open


async def test_refusal_while_closed_takes_a_voice_message(settings, quick, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, quick, False)
    claude = fake_claude_factory([message(stop_reason="refusal")])
    session, stt, tts, control = make_session(settings, quick, pims, claude)
    await session.start()
    await say(stt, "something odd")
    assert "our office is closed" in tts.spoken[-2] and "{" not in tts.spoken[-2]
    assert tts.spoken[-1] == quick.messages.start_say
    assert not control.transfers  # nobody to transfer to after hours
    session.feed_audio(b"\x01\x02" * 800)
    await say(stt, "Please call me back about Biscuit's food order")
    await finished(session)
    assert tts.spoken[-1] == quick.say(quick.fallbacks.message_saved) and control.hung_up
    assert len(claude.requests) == 1  # the model wasn't asked again
    _, log = saved_log(settings)
    [req] = log["requests"]
    assert req["taken_without_assistant"] and req["verbatim"] == "Please call me back about Biscuit's food order"
    assert req["mailbox"] == quick.messages.default_id() and req["audio"].endswith("_msg1.wav")
    assert log["outcome"] == "message taken (assistant unavailable)"


async def test_api_down_while_closed_and_caller_says_nothing(settings, quick, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, quick, False)
    claude = fake_claude_factory([api_down()])
    session, stt, tts, control = make_session(settings, quick, pims, claude)
    await session.start()
    await say(stt, "Hi, I have a question")
    await finished(session)
    spoken = " ".join(tts.spoken)
    assert "having trouble on my end" in spoken and "cozy cats dot vet slash emergencies" in spoken
    assert tts.spoken[-1] == quick.say(quick.fallbacks.no_message) and control.hung_up
    _, log = saved_log(settings)
    assert log["outcome"] == "no message left (assistant unavailable)"


async def test_api_down_and_transfer_fails_still_takes_a_message(settings, quick, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, quick, True)
    claude = fake_claude_factory([api_down()])
    session, stt, tts, control = make_session(settings, quick, pims, claude, transfer_ok=False)
    await session.start()
    await say(stt, "Hi, I have a question")
    await asyncio.sleep(0.1)
    assert control.transfers == ["sip:6000@pbx"]
    i = tts.spoken.index(quick.fallbacks.trouble_open)
    assert tts.spoken[i + 1] == quick.say(quick.fallbacks.nobody_available)
    session.feed_audio(b"\x01\x02" * 800)
    await say(stt, "Please call me back about Miso")
    await finished(session)
    _, log = saved_log(settings)
    [req] = log["requests"]
    assert req["verbatim"] == "Please call me back about Miso" and req["taken_without_assistant"]


async def test_failed_emergency_transfer_gives_the_scripted_referral(settings, script, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, script, True)
    claude = fake_claude_factory([message(text_block("Okay, please head there now. Goodbye."), tool_block(
        "end_call", {"flow": "emergency", "urgency": "emergency", "summary": "Referred to ER.", "answers": [],
                     "outcome": "referred to emergency hospital"}))])
    session, stt, tts, control = make_session(settings, script, pims, claude, transfer_ok=False)
    await session.start()
    await say(stt, "my cat is having trouble breathing")
    await asyncio.sleep(0.1)
    assert control.transfers == ["sip:6000@pbx"]
    referral = script.say(script.emergency_response.say_when_transfer_fails)
    assert referral in tts.spoken and "{" not in referral
    assert "emergency animal hospital" in referral and "cozy cats dot vet slash emergencies" in referral
    await say(stt, "okay thank you")
    await finished(session)
    # The model was told what the caller already heard, so it doesn't contradict it.
    note = claude.requests[0]["messages"]
    assert any("did not go through" in str(m.get("content")) for m in note)
    # Live run, Dec 2026: the model repeated the referral and never hung up, so the note says when to end the call.
    assert any("call end_call" in str(m.get("content")) and "Don't repeat it" in str(m.get("content")) for m in note)


class LoudSink(FakeSink):
    def __init__(self):
        super().__init__()
        self.cleared = 0

    def pending_ms(self):
        return 2000.0

    def clear(self):
        self.cleared += 1


async def test_protected_lines_are_not_interrupted(settings, script, pims, fake_claude_factory):
    session, *_ = make_session(settings, script, pims, fake_claude_factory([]))
    session.sink = LoudSink()
    session.barge_in, session._speaking = True, True
    session._protected = True
    await session._on_speech_started()
    session.feed_dtmf("5")
    assert not session._interrupted and session.sink.cleared == 0
    session._protected = False  # an ordinary line can be talked over
    await session._on_speech_started()
    assert session._interrupted and session.sink.cleared == 1


async def test_no_transfer_to_staff_after_hours(script, pims, monkeypatch):
    from vetagent.tools import CallState, ToolExecutor

    clinic(monkeypatch, script, False)
    state = CallState(caller_number="4105550142")
    ex = ToolExecutor(pims, state, script)
    text, err = await ex.run("transfer_to_staff", {"reason": "wants a person", "urgency": "routine"})
    assert err and state.transfer is None
    assert "gone home for the day" in text and "{" not in text and "record_voice_message" in text
    text, err = await ex.run("transfer_to_staff", {"reason": "breathing", "urgency": "emergency"})
    assert err and state.transfer is None and "emergency referral" in text
    script.emergency_response.action_when_closed = "transfer"  # a clinic with an on-call vet
    text, err = await ex.run("transfer_to_staff", {"reason": "breathing", "urgency": "emergency"})
    assert not err and state.transfer
    clinic(monkeypatch, script, True)
    state.transfer = None
    text, err = await ex.run("transfer_to_staff", {"reason": "wants a person", "urgency": "routine"})
    assert not err and state.transfer


async def test_after_hours_context_says_nobody_can_take_a_transfer(settings, script, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, script, False)
    session, *_ = make_session(settings, script, pims, fake_claude_factory([]))
    assert "Nobody is there to take a transfer" in session._call_context([])


def test_sample_values_are_flagged(script):
    script.clinic.name, script.clinic.phone = "Example Animal Hospital", "410-555-0100"
    script.clinic.emergency_website = ""
    warnings = script.placeholder_warnings()
    assert any("emergency_hospital" in w for w in warnings) and any("clinic name" in w for w in warnings)
    script.clinic.name, script.clinic.phone = "Whiskers Cat Clinic", "410-321-4567"
    script.clinic.emergency_hospital = EmergencyHospital(name="Maryland ER", phone="410-555-0911")
    assert any("sample data" in w for w in script.placeholder_warnings())
    script.clinic.emergency_hospital.phone = "410-321-9999"
    assert script.placeholder_warnings() == []
    script.clinic.emergency_hospital = None
    script.clinic.emergency_website = "https://cozycats.vet/emergencies"  # the website alone is enough
    assert script.placeholder_warnings() == []


def test_website_referral_in_the_fallback_lines(script):
    # The clinic refers to several emergency hospitals listed on its website: no hospital name or number is spoken.
    assert script.clinic.emergency_hospital is None
    line = script.say(script.fallbacks.nobody_available)
    assert "emergency animal hospital" in line and "cozy cats dot vet slash emergencies" in line and "{" not in line
    assert "cozycats.vet/emergencies" in script.clinic.emergency_referral  # what the model is told
    assert "Never name a hospital" in script.clinic.emergency_referral


async def test_silence_reprompts_once_then_ends(settings, script, pims, fake_claude_factory):
    script.call_limits.reprompt_after_s = 0.1
    script.call_limits.goodbye_after_s = 0.1
    session, stt, tts, control = make_session(settings, script, pims, fake_claude_factory([]))
    await session.start()
    await finished(session)
    assert tts.spoken[-2] == "Are you still there?"
    assert tts.spoken[-1].startswith("I'm sorry, I can't hear you") and "{" not in tts.spoken[-1]
    assert control.hung_up
    _, log = saved_log(settings)
    assert log["outcome"] == "caller stopped responding"


async def test_answering_the_reprompt_carries_on(settings, script, pims, fake_claude_factory):
    script.call_limits.reprompt_after_s = 0.1
    script.call_limits.goodbye_after_s = 5
    claude = fake_claude_factory([message(text_block("Great. How can I help?"))])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await asyncio.sleep(0.2)
    assert tts.spoken[-1] == "Are you still there?"
    await say(stt, "Yes, sorry")
    assert tts.spoken[-1] == "Great. How can I help?" and not control.hung_up
    await session.caller_hung_up()


async def test_long_calls_wrap_up_then_end(settings, script, pims, fake_claude_factory, monkeypatch):
    claude = fake_claude_factory([message(text_block("Sure.")), message(text_block("And then?"))])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    monkeypatch.setattr(type(session.state), "elapsed", lambda self: 11 * 60)
    await say(stt, "Let me tell you about my cat")
    await say(stt, "So anyway")
    assert any("Wrap up now" in str(m.get("content")) for m in claude.requests[1]["messages"])
    monkeypatch.setattr(type(session.state), "elapsed", lambda self: 16 * 60)
    claude.replies.append(message(text_block("Okay.")))
    await say(stt, "and another thing")
    await finished(session)
    assert tts.spoken[-1] == script.call_limits.max_call_say and control.hung_up
