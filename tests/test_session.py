"""End-to-end call flows with a fake Claude, fake speech, and the mock PIMS."""

from __future__ import annotations

import asyncio
import json

import pytest

from vetagent.session import CallSession
from vetagent.tools import CallState, ToolExecutor

from .conftest import message, text_block, tool_block


class FakeSTT:
    def __init__(self):
        self.on_utterance = None
        self.on_speech_started = None
        self.closed = False

    async def start(self): ...

    def feed(self, pcm): ...

    async def close(self):
        self.closed = True


class FakeTTS:
    def __init__(self):
        self.spoken = []

    async def synthesize(self, text):
        self.spoken.append(text)
        yield b"\x00" * 320

    async def aclose(self): ...


class FakeSink:
    def __init__(self):
        self.bytes = 0

    def write(self, pcm):
        self.bytes += len(pcm)

    def clear(self): ...

    def pending_ms(self):
        return 0.0


class FakeControl:
    def __init__(self, transfer_ok=True):
        self.transfer_ok = transfer_ok  # True/False, or a list: one result per attempt
        self.transfers = []
        self.handoffs = []
        self.hung_up = False

    async def transfer(self, target, announce=b"", display="", number=""):
        self.transfers.append(target)
        self.handoffs.append({"announce": announce, "display": display, "number": number})
        if isinstance(self.transfer_ok, list):
            return self.transfer_ok.pop(0)
        return self.transfer_ok

    async def hangup(self):
        self.hung_up = True


def make_session(settings, script, pims, claude, caller="4105550142", transfer_ok=True, caller_id=None):
    stt, tts, control = FakeSTT(), FakeTTS(), FakeControl(transfer_ok)
    session = CallSession(
        settings=settings,
        script=script,
        pims=pims,
        llm_client=claude,
        stt=stt,
        tts=tts,
        sink=FakeSink(),
        control=control,
        caller_number=caller,
        caller_id=caller_id,
        transfer_target="sip:6000@pbx",
    )
    session.playback_settle_s = 0
    return session, stt, tts, control


async def say(stt, text):
    await stt.on_utterance(text)
    await asyncio.sleep(0.05)  # let the agent finish its turn before the caller speaks again


async def finished(session):
    await asyncio.wait_for(session.wait_finished(), timeout=5)


async def test_known_caller_appointment_flow(settings, script, pims, fake_claude_factory):
    claude = fake_claude_factory(
        [
            message(text_block("Great, Dana. Is this for Biscuit or Miso?")),
            message(
                text_block("Got it. I'll pass that along and the team will confirm a time."),
                tool_block(
                    "request_appointment",
                    {
                        "patient_name": "Biscuit",
                        "species": "cat",
                        "patient_id": "P2001",
                        "visit_type": "wellness exam",
                        "urgency": "routine",
                        "preferred_times": "Tuesday mornings",
                        "notes": "annual exam and vaccines",
                    },
                ),
            ),
            message(text_block("Is there anything else I can help with?")),
            message(
                text_block("Thanks for calling, have a great day!"),
                tool_block(
                    "end_call",
                    {
                        "flow": "appointment",
                        "urgency": "routine",
                        "summary": "Dana requested a wellness exam for Biscuit, Tuesday mornings.",
                        "answers": [{"question_id": "preferred_times", "answer": "Tuesday mornings"}],
                        "outcome": "appointment requested",
                    },
                    id="tu_2",
                ),
            ),
        ]
    )
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()

    assert "Am I speaking with Dana" in tts.spoken[0]
    await say(stt, "Yes, I need to book a checkup")
    await say(stt, "Biscuit, Tuesday mornings are best")
    await asyncio.sleep(0.05)
    await say(stt, "No, that's all")
    await finished(session)

    # Greeting and call context are seeded; the system prompt and tools are stable.
    first = claude.requests[0]
    assert first["messages"][0]["role"] == "user" and "Call context" in first["messages"][0]["content"]
    assert "Biscuit" in first["messages"][0]["content"]  # records were injected
    assert first["messages"][1]["role"] == "assistant"
    assert first["model"] == "claude-sonnet-5-5" and first["output_config"] == {"effort": "low"}
    assert first["fallbacks"] == "default" and first["betas"] == ["server-side-fallback-2026-07-01"]
    assert all(r["system"] == first["system"] and r["tools"] == first["tools"] for r in claude.requests)

    # The tool result went back to the model before it continued.
    second_turn_followup = claude.requests[2]["messages"]
    assert any(
        m["role"] == "user" and isinstance(m["content"], list) and m["content"][0]["type"] == "tool_result"
        for m in second_turn_followup
    )

    assert control.hung_up and not control.transfers
    assert session.outcome == "appointment requested"
    assert pims.communications[0].client_id == "C1001"
    assert pims.communications[0].patient_ids == ["P2001"]
    assert "Tuesday mornings" in pims.communications[0].summary
    log_files = list((settings.base_dir / settings.call_log_dir).glob("*.json"))
    assert len(log_files) == 1
    saved = json.loads(log_files[0].read_text())
    assert saved["requests"][0]["visit_type"] == "wellness exam"
    assert saved["llm_usage"] and stt.closed


async def test_red_flag_transfers_without_waiting_for_model(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    claude = fake_claude_factory([])  # the model must not be called
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await say(stt, "My cat just chewed on a lily from the bouquet")
    await finished(session)

    assert claude.requests == []
    assert "connecting you" in tts.spoken[-1]
    assert control.transfers == ["sip:6000@pbx"]
    assert session.state.red_flags == ["toxin"]
    assert pims.communications[0].urgency == "emergency"


async def test_red_flag_after_hours_gives_referral_and_continues(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: False)
    claude = fake_claude_factory(
        [
            message(
                text_block("Okay. Please head there now. Take care."),
                tool_block("end_call", {"flow": "sick_or_injured", "urgency": "emergency", "summary": "Seizure after hours; referred to ER.", "answers": [], "outcome": "referred to emergency hospital"}),
            )
        ]
    )
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await say(stt, "She's having a seizure")
    await asyncio.sleep(0.05)
    referral = tts.spoken[-1]
    assert "emergency animal hospital" in referral and referral.count("cozy cats dot vet slash emergencies") == 2
    assert not any(ch.isdigit() for ch in referral)  # no hospital name or number is read out
    assert not control.transfers
    await say(stt, "No I've got it, thank you")
    await finished(session)
    # The model saw the emergency exchange in its history.
    msgs = claude.requests[0]["messages"]
    assert msgs[-3]["content"] == "She's having a seizure" and "slash emergencies" in msgs[-2]["content"]
    assert control.hung_up


async def test_failed_transfer_falls_back_to_assistant(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    claude = fake_claude_factory(
        [
            message(
                text_block("Sure, let me get someone for you."),
                tool_block("transfer_to_staff", {"reason": "Caller asked for a person", "urgency": "routine"}),
            ),
            message(text_block("I'm sorry, nobody is free right now. Can I take a message?")),
        ]
    )
    session, stt, tts, control = make_session(settings, script, pims, claude, transfer_ok=False)
    await session.start()
    await say(stt, "Can I talk to a real person")
    await asyncio.sleep(0.1)
    assert control.transfers == ["sip:6000@pbx"]
    assert session.state.transfer_failed
    assert "take a message" in tts.spoken[-1]
    # The failure note went in as a mid-conversation system message after the tool result.
    last = claude.requests[1]["messages"]
    assert last[-1]["role"] == "system" and "didn't pick up" in last[-1]["content"]
    assert "try the team again" in last[-1]["content"]
    await session.caller_hung_up()
    assert pims.communications[0].outcome == "caller hung up"


async def test_refusal_hands_off_to_staff(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    claude = fake_claude_factory([message(stop_reason="refusal")])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await say(stt, "something odd")
    await finished(session)
    assert control.transfers and "connect you with our team" in tts.spoken[-1]


async def test_unknown_caller_lookup_tool(pims):
    state = CallState(caller_number="")
    ex = ToolExecutor(pims, state)
    # A last name alone finds nothing and names nobody.
    text, err = await ex.run("lookup_client", {"last_name": "Shah"})
    assert err and "Pepper" not in text and "Priya" not in text and state.client is None
    # Last name with the wrong cat: no match, and no hint about who is a client.
    text, err = await ex.run("lookup_client", {"last_name": "Shah", "pet_name": "Biscuit"})
    assert not err and "No single record" in text and "Shah" not in text and state.client is None
    # Last name plus their cat's name works.
    text, err = await ex.run("lookup_client", {"last_name": "Shah", "pet_name": "pepper"})
    assert not err and "Pepper" in text and state.client.id == "C1002"
    assert state.identified_by == "last name and cat's name"
    text, err = await ex.run("Lookup_Client", {"phone": "(410) 555-0142"})  # tolerant of name case
    assert not err and "Biscuit" in text and state.identified_by == "phone number"
    # The model never sees staff alerts, birth dates or appointment times.
    for hidden in ("alerts", "birth_date", "last_visit", "upcoming_appointments", "allergic"):
        assert hidden not in text.lower()
    assert '"has_upcoming_appointment"' in text
    text, err = await ex.run("book_surgery", {})
    assert err and "Unknown tool" in text


async def test_pbx_dropping_our_leg_during_transfer_is_not_a_hangup(settings, script, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    claude = fake_claude_factory(
        [message(text_block("Connecting you now."), tool_block("transfer_to_staff", {"reason": "wants a person", "urgency": "routine"}))]
    )
    session, stt, tts, control = make_session(settings, script, pims, claude)

    async def transfer(target):
        await session.caller_hung_up()  # BYE from the PBX arrives before the NOTIFY result
        return True

    control.transfer = transfer
    await session.start()
    await say(stt, "Let me talk to someone")
    await finished(session)
    assert session.outcome.startswith("transferred to staff")
    assert pims.communications[0].outcome.startswith("transferred to staff")


async def test_shared_phone_names_nobody_until_first_name(pims):
    from vetagent.pims.base import Client, Patient

    pims.clients.append(Client(id="C9", first_name="Sam", last_name="Morales", phones=["4105550142"],
                               patients=[Patient(id="P9", name="Tofu", species="cat")]))
    state = CallState(caller_number="")
    ex = ToolExecutor(pims, state)
    text, err = await ex.run("lookup_client", {"phone": "410-555-0142"})
    assert not err and "Several records" in text and state.client is None
    for name in ("Dana", "Sam", "Biscuit", "Tofu"):
        assert name not in text
    text, err = await ex.run("lookup_client", {"phone": "410-555-0142", "first_name": "sam"})
    assert not err and "Tofu" in text and state.client.id == "C9"


async def test_unanswered_transfer_can_be_tried_again(settings, script, pims, fake_claude_factory, monkeypatch, tmp_path):
    """Attended transfer: nobody answers, the caller asks to try again, and the second ring is answered.
    The Live page follows along: ringing, back to talking with one attempt, then handed to staff."""
    from vetagent.live import LiveCalls, read_status

    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    claude = fake_claude_factory(
        [
            message(text_block("Okay, I'll connect you with a member of our team now. One moment."),
                    tool_block("transfer_to_staff", {"reason": "Caller asked for a person", "urgency": "routine"})),
            message(text_block("Sorry, the team didn't pick up. Would you like to leave a message, or should I try again?")),
            message(text_block("Okay, I'll try them again now. One moment."),
                    tool_block("transfer_to_staff", {"reason": "Caller asked for a person", "urgency": "routine"})),
        ]
    )
    session, stt, tts, control = make_session(settings, script, pims, claude, transfer_ok=[False, True])
    live = LiveCalls(tmp_path / "live.json")
    session.live, session.call_ref = live, "call-1"
    live.add("call-1", "4105550142")
    await session.start()
    await say(stt, "Can I talk to a real person")
    await asyncio.sleep(0.1)
    call = read_status(tmp_path / "live.json")["calls"][0]
    assert call["status"] == "talking" and call["transfer_attempts"] == 1 and call["urgency"] == "routine"
    assert "try again" in tts.spoken[-1]
    await say(stt, "Please try again")
    await asyncio.sleep(0.1)
    assert control.transfers == ["sip:6000@pbx", "sip:6000@pbx"]
    assert session.outcome.startswith("transferred")
    assert [a["ok"] for a in session.state.actions if a["kind"] == "transfer"] == [False, True]


async def test_live_page_shows_an_emergency_at_once(settings, script, pims, fake_claude_factory, monkeypatch, tmp_path):
    from vetagent.live import LiveCalls, read_status

    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    claude = fake_claude_factory([message(text_block("Okay."))])
    session, stt, tts, control = make_session(settings, script, pims, claude, transfer_ok=True)
    live = LiveCalls(tmp_path / "live.json")
    session.live, session.call_ref = live, "call-1"
    live.add("call-1", "4105550142")
    await session.start()
    await say(stt, "She's having a seizure")
    await asyncio.sleep(0.1)
    calls = read_status(tmp_path / "live.json")["calls"]
    assert calls[0]["urgency"] == "emergency" and calls[0]["red_flags"] == 1
    assert session.state.urgency == "emergency"


async def test_desk_hears_who_is_being_transferred(settings, script, pims, fake_claude_factory, monkeypatch):
    """Attended transfer: the desk phone shows the client and urgency, and staff hear one line before the caller."""
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: True)
    claude = fake_claude_factory([
        message(text_block("Since Miso should be seen today, I'll connect you with our team now. One moment."),
                tool_block("transfer_to_staff", {"reason": "Miso vomiting since this morning", "urgency": "same_day"})),
    ])
    from vetagent.config import SipSettings

    settings.sip = SipSettings(registrar="pbx", domain="pbx", username="6100", transfer_target="sip:6000@pbx")
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await say(stt, "Miso keeps throwing up")
    await asyncio.sleep(0.1)
    [h] = control.handoffs
    agent = script.clinic.agent_name
    assert h["display"] == f"{agent}: Dana Morales, same day" and h["number"] == "4105550142"
    assert h["announce"]  # synthesized before ringing
    intro = next(a for a in session.state.actions if a["kind"] == "transfer_introduction")["text"]
    assert intro == (f"Hi, it's {agent} with a transfer: Dana Morales, same day. Miso vomiting since this morning. "
                     "Connecting you now.")


async def test_agent_name_is_respelled_for_the_voice_only(settings, script, pims, fake_claude_factory):
    script.clinic.agent_name, script.clinic.agent_name_say = "Siobhan", "Shivawn"
    session, stt, tts, control = make_session(settings, script, pims, fake_claude_factory([]))
    await session.start()
    assert "this is Shivawn," in tts.spoken[0] and "Siobhan" not in tts.spoken[0]
    assert "this is Siobhan," in session.state.transcript[0][-1]  # the record keeps the written name


async def test_transfer_introduction_uses_the_spoken_name(settings, script, pims, fake_claude_factory):
    from vetagent.config import SipSettings

    script.clinic.agent_name, script.clinic.agent_name_say = "Siobhan", "Shivawn"
    settings.sip = SipSettings(registrar="pbx", domain="pbx", username="6100", transfer_target="sip:6000@pbx")
    session, stt, tts, control = make_session(settings, script, pims, fake_claude_factory([]))
    session.state.transfer = {"reason": "Miso vomiting", "urgency": "same_day"}
    details = await session._handoff_details()
    assert "it's Shivawn with a transfer" in tts.spoken[-1]
    assert details["display"].startswith("Siobhan: ")


def test_spoken_name_is_optional(script):
    script.clinic.agent_name, script.clinic.agent_name_say = "Mia", ""
    assert script.for_voice("Hi, it's Mia.") == "Hi, it's Mia."
    assert "is pronounced" not in script.render_system_prompt()
    script.clinic.agent_name, script.clinic.agent_name_say = "Siobhan", "Shivawn"
    assert script.for_voice("Siobhan's here, not Siobhanna.") == "Shivawn's here, not Siobhanna."
    assert 'Your name is pronounced "Shivawn"' in script.render_system_prompt()


async def test_renaming_in_the_script_changes_the_name_everywhere(settings, script, pims, fake_claude_factory):
    from vetagent.config import SipSettings

    old = script.clinic.agent_name
    script.clinic.agent_name, script.clinic.agent_name_say = "Robin", ""
    settings.sip = SipSettings(registrar="pbx", domain="pbx", username="6100", transfer_target="sip:6000@pbx")
    session, stt, tts, control = make_session(settings, script, pims, fake_claude_factory([]))
    await session.start()
    session.state.transfer = {"reason": "Miso vomiting", "urgency": "same_day"}
    details = await session._handoff_details()
    session.state.transfer = None
    await session.caller_hung_up()
    await finished(session)
    note = pims.communications[-1]
    seen = [tts.spoken[0], tts.spoken[-1], details["display"], note.agent_name, note.transcript,
            script.render_system_prompt()]
    assert all("Robin" in s and old not in s for s in seen)
