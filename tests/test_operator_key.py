"""Pressing 0 on its own reaches a person: straight to the front desk while open, the usual rules otherwise."""

from __future__ import annotations

import asyncio
import json

from .conftest import message, text_block
from .test_messages import saved_log
from .test_session import finished, make_session


def clinic(monkeypatch, script, open_now, lunch=False):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: open_now)
    monkeypatch.setattr(type(script), "at_lunch", lambda self, at=None: lunch)


async def press(session, keys):
    for k in keys:
        session.feed_dtmf(k)
    await asyncio.sleep(0.05)


def sent_to_model(claude) -> str:
    return json.dumps(claude.requests[-1]["messages"])


async def test_zero_while_open_transfers_without_the_model(settings, script, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, script, True)
    claude = fake_claude_factory([])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await press(session, "0")
    await finished(session)
    assert control.transfers == ["sip:6000@pbx"]
    assert tts.spoken[-1] == script.keypad.operator_say
    assert not claude.requests  # no model round trip
    _, log = saved_log(settings)
    assert log["outcome"].startswith("transferred to staff: Caller pressed 0")
    assert any(a["kind"] == "operator_key" and a["clinic_open"] and not a["lunch"] for a in log["actions"])


async def test_zero_inside_a_number_is_a_digit(settings, script, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, script, True)
    session, stt, tts, control = make_session(settings, script, pims, fake_claude_factory([]))
    await session.start()
    await press(session, "4105550142")
    assert not control.transfers
    assert tts.spoken[-1].startswith("I have four one zero")


async def test_zero_at_lunch_is_a_request_for_a_person(settings, script, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, script, True, lunch=True)
    claude = fake_claude_factory([message(text_block("Our team is on their lunch break right now."))])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await press(session, "0")
    assert not control.transfers
    assert "[caller pressed 0 to reach a person]" in sent_to_model(claude)


async def test_zero_when_closed_is_a_request_for_a_person(settings, script, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, script, False)
    claude = fake_claude_factory([message(text_block("Our team has gone home for the day."))])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await press(session, "0")
    assert not control.transfers
    assert "[caller pressed 0 to reach a person]" in sent_to_model(claude)


async def test_operator_key_can_be_turned_off(settings, script, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, script, True)
    script.keypad.operator_key = ""
    session, stt, tts, control = make_session(settings, script, pims, fake_claude_factory([]))
    await session.start()
    await press(session, "0")
    assert not control.transfers and session._digits == "0"


async def test_zero_works_with_number_entry_off(settings, script, pims, fake_claude_factory, monkeypatch):
    clinic(monkeypatch, script, True)
    script.keypad.enabled = False
    session, stt, tts, control = make_session(settings, script, pims, fake_claude_factory([]))
    await session.start()
    await press(session, "0")
    await finished(session)
    assert control.transfers


async def test_unanswered_zero_transfer_goes_back_to_the_assistant(settings, script, pims, fake_claude_factory,
                                                                   monkeypatch):
    clinic(monkeypatch, script, True)
    claude = fake_claude_factory([message(text_block("Sorry, the team didn't pick up. Shall I take a message?"))])
    session, stt, tts, control = make_session(settings, script, pims, claude, transfer_ok=False)
    await session.start()
    await press(session, "0")
    await asyncio.sleep(0.05)
    assert control.transfers and not session._finished.is_set()
    assert "Shall I take a message?" in tts.spoken[-1]


def test_prompt_mentions_the_operator_key(script):
    assert "Pressing 0 on its own means the caller wants a person" in script.render_system_prompt()


async def test_greeting_offers_a_person_only_when_someone_is_there(settings, script, pims, fake_claude_factory,
                                                                    monkeypatch):
    option = script.greeting.person_option
    assert option
    for open_now, lunch, offered in [(True, False, True), (True, True, False), (False, False, False)]:
        clinic(monkeypatch, script, open_now, lunch)
        session, stt, tts, control = make_session(settings, script, pims, fake_claude_factory([]))
        await session.start()
        assert (option in tts.spoken[0]) is offered
        assert "{" not in tts.spoken[0] and "  " not in tts.spoken[0] and ".." not in tts.spoken[0]
