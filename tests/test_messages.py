"""Messages as the voicemail replacement: voice messages, mailboxes, hang-ups, unfinished calls."""

from __future__ import annotations

import asyncio
import json
import wave

import pytest

from vetagent.script import load_script
from vetagent.tools import CallState, ToolExecutor, tool_definitions

from .conftest import ROOT, message, text_block, tool_block
from .test_session import finished, make_session, say

VOICE = tool_block("record_voice_message", {"about": "Miso's blood work"}, id="tu_v")


def take_message(**extra):
    args = {"topic": "Miso's thyroid results", "mailbox": "medical", "urgency": "routine",
            "message": "Asking about thyroid results and dose.", **extra}
    return tool_block("take_message", args, id="tu_m")


def end_call(id="tu_end"):
    return tool_block("end_call", {"flow": "general", "urgency": "routine", "summary": "Left a message.",
                                   "answers": [], "outcome": "message taken"}, id=id)


def last_text(request) -> str:
    content = request["messages"][-1]["content"]
    return content if isinstance(content, str) else " ".join(b.get("text", "") for b in content if b.get("type") == "text")


def saved_log(settings):
    [f] = (settings.base_dir / settings.call_log_dir).glob("*.json")
    return f, json.loads(f.read_text())


@pytest.fixture
def quick(script):
    script.messages.end_silence_s = 0.15
    script.messages.no_speech_s = 0.2
    return script


async def test_voice_message_words_and_recording_are_attached(settings, quick, pims, fake_claude_factory):
    claude = fake_claude_factory([
        message(VOICE),
        message(text_block("Thanks, Dana. Is there anything you'd like to add?")),
        message(take_message()),  # refused until the callback number is read back
        message(text_block("Is four one zero, five five five, zero one four two the best number to reach you?")),
        message(take_message(callback_confirmed=True)),
        message(text_block("I've passed your message to our team, and someone will call you back."), end_call()),
    ])
    session, stt, tts, control = make_session(settings, quick, pims, claude)
    await session.start()
    await say(stt, "Can I leave a message for the doctor?")
    assert tts.spoken[-1] == quick.messages.start_say  # the system's line, not the model's

    session.feed_audio(b"\x01\x02" * 800)  # 0.2 s of the caller's voice
    await say(stt, "Hi, this is Dana. I wanted to ask about Miso's thyroid results")
    session.feed_audio(b"\x03\x04" * 800)
    await say(stt, "and whether we should change his dose. That's all.")
    assert "anything you'd like to add" in tts.spoken[-1]

    # The model got the caller's exact words, once, as their turn.
    assert last_text(claude.requests[1]) == ('[Voice message finished (caller said they were done). The caller said: "Hi, this is Dana. '
                    'I wanted to ask about Miso\'s thyroid results and whether we should change his dose"]')

    await say(stt, "No, that's everything")
    await say(stt, "Yes it is")
    await finished(session)
    log_file, log = saved_log(settings)
    [req] = log["requests"]
    assert req["mailbox"] == "medical" and req["type"] == "message"
    assert req["verbatim"].startswith("Hi, this is Dana.") and req["verbatim"].endswith("change his dose")
    assert req["voice_ended_by"] == "caller said they were done"
    with wave.open(str(log_file.parent / req["audio"])) as w:
        assert w.getframerate() == 8000 and w.getnframes() == 1600
    assert req["audio"] == log_file.stem + "_msg1.wav"
    kinds = [a["kind"] for a in log["actions"]]
    assert "voice_message_started" in kinds and "voice_message" in kinds
    # The caller's words during the message were not sent to the model one by one.
    assert len(claude.requests) == 6


async def test_pause_pound_and_silence_end_the_message(settings, quick, pims, fake_claude_factory):
    claude = fake_claude_factory([
        message(VOICE),
        message(text_block("Got it. Anything to add?")),
        message(VOICE),  # caller wants to add more
        message(text_block("Okay. Anything else?")),
        message(VOICE),
        message(text_block("Okay.")),
    ])
    session, stt, tts, control = make_session(settings, quick, pims, claude)
    await session.start()
    await say(stt, "I'd like to leave a voicemail")
    await say(stt, "Please call me about the invoice")
    await asyncio.sleep(0.3)  # pause ends it
    assert "caller paused" in last_text(claude.requests[1])

    await say(stt, "Actually yes, one more thing")
    await say(stt, "It's from December")
    session.feed_dtmf("#")
    await asyncio.sleep(0.05)
    assert "caller pressed #" in last_text(claude.requests[3])
    assert session.state.voice_message["text"] == "Please call me about the invoice It's from December"

    await say(stt, "one more")
    await asyncio.sleep(0.4)  # nothing said at all
    assert "didn't say anything" in last_text(claude.requests[5])
    await session.caller_hung_up()


async def test_hang_up_during_voice_message_keeps_it(settings, quick, pims, fake_claude_factory):
    quick.messages.end_silence_s = 5
    claude = fake_claude_factory([message(VOICE)])
    session, stt, tts, control = make_session(settings, quick, pims, claude)
    await session.start()
    await say(stt, "Can I leave a message?")
    session.feed_audio(b"\x00\x01" * 400)
    await say(stt, "Hi it's Dana, please call me back about Biscuit's dental")
    await session.caller_hung_up()
    await finished(session)

    _, log = saved_log(settings)
    [req] = log["requests"]
    assert req["saved_on_hangup"] and req["mailbox"] == "front_desk"
    assert req["verbatim"] == "Hi it's Dana, please call me back about Biscuit's dental"
    assert req["callback_number"] == "4105550142" and not req["callback_confirmed"]
    assert req["voice_ended_by"] == "caller hung up" and req["audio"].endswith("_msg1.wav")
    assert "Biscuit's dental" in str(pims.communications[0].requests)  # the PIMS note has it too
    assert len(claude.requests) == 1


async def test_emergency_words_during_a_message_are_handled_now(settings, quick, pims, fake_claude_factory, monkeypatch):
    monkeypatch.setattr(type(quick), "is_open", lambda self, at=None: True)
    quick.messages.end_silence_s = 5
    claude = fake_claude_factory([message(VOICE)])
    session, stt, tts, control = make_session(settings, quick, pims, claude)
    await session.start()
    await say(stt, "I want to leave a message")
    await say(stt, "my cat just chewed on a lily leaf")
    await finished(session)
    assert control.transfers == ["sip:6000@pbx"]
    assert session.state.red_flags == ["toxin"]
    _, log = saved_log(settings)
    assert not [r for r in log["requests"] if r["type"] == "message"]  # not left in a mailbox
    assert any(line["text"] == "my cat just chewed on a lily leaf" for line in log["transcript_lines"])


async def test_unfinished_call_goes_to_inbox(settings, script, pims, fake_claude_factory):
    claude = fake_claude_factory([message(text_block("Sure, which cat is this for?"))])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await say(stt, "Hi, I need to talk to someone about my bill from last week")
    await session.caller_hung_up()
    await finished(session)
    _, log = saved_log(settings)
    [req] = log["requests"]
    assert req["type"] == "unfinished" and "my bill from last week" in req["message"]
    assert req["callback_number"] == "4105550142"


@pytest.mark.parametrize("words,setting,expected", [
    ("Hello?", True, 0),  # too few words
    ("Hi, I need to talk to someone about my bill", False, 0),  # turned off
])
async def test_unfinished_call_limits(settings, script, pims, fake_claude_factory, words, setting, expected):
    script.messages.unfinished_calls = setting
    claude = fake_claude_factory([message(text_block("Hi there."))])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await say(stt, words)
    await session.caller_hung_up()
    await finished(session)
    _, log = saved_log(settings)
    assert len(log["requests"]) == expected


async def test_completed_call_is_not_unfinished(settings, script, pims, fake_claude_factory):
    claude = fake_claude_factory([message(text_block("We're open until six. Bye!"), end_call())])
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await say(stt, "What time are you open until tonight please")
    await finished(session)
    _, log = saved_log(settings)
    assert log["requests"] == []


async def test_mailbox_falls_back_to_default(script, pims):
    state = CallState(caller_number="4105550142")
    ex = ToolExecutor(pims, state, script)
    script.keypad.confirm_callback = False
    text, err = await ex.run("take_message", {"topic": "x", "mailbox": "nope", "message": "m", "urgency": "routine"})
    assert not err and state.requests[0]["mailbox"] == "front_desk"


async def test_voice_messages_off(script, pims):
    script.messages.voice_messages = False
    assert "record_voice_message" not in [t["name"] for t in tool_definitions(script)]
    assert "record_voice_message" not in script.render_system_prompt()
    _, err = await ToolExecutor(pims, CallState(caller_number=""), script).run("record_voice_message", {"about": ""})
    assert err


def test_prompt_and_tools_list_mailboxes(clinic_script):
    script = clinic_script  # as written (the plain fixture drops the lunch break)
    tools = {t["name"]: t for t in tool_definitions(script)}
    assert tools["take_message"]["input_schema"]["properties"]["mailbox"]["enum"] == ["front_desk", "medical", "billing_records"]
    assert "mailbox" in tools["take_message"]["input_schema"]["required"]
    assert "record_voice_message" in tools
    prompt = script.render_system_prompt()
    assert "<messages>" in prompt and "- medical: Medical team. For:" in prompt
    assert prompt == load_script(ROOT / "config" / "script.yaml").render_system_prompt()  # stable for caching


@pytest.mark.parametrize("text,expected", [
    ("Please call me back. That's all.", ("Please call me back", True)),
    ("Thats all!", ("", True)),
    ("That\u2019s all.", ("", True)),
    ("End of message.", ("", True)),
    ("I'm done with his pills, that's it.", ("I'm done with his pills, that's it.", False)),  # no longer end phrases
    ("I\u2019m done.", ("I\u2019m done.", False)),
    ("that is all", ("", True)),
    ("basketball", ("basketball", False)),
    ("it's all fine", ("it's all fine", False)),
    ("She's done eating", ("She's done eating", False)),
])
def test_end_phrases(script, text, expected):
    assert script.messages.strip_end_phrase(text) == expected


# ---- callback read-back found by the Sonnet vs Haiku benchmark (Dec 2026) --------------------------------------

def test_spoken_numbers():
    from vetagent.tools import spoken_numbers

    assert spoken_numbers("Is four one zero, five five five, zero one four two the best number?") == {"4105550142"}
    assert spoken_numbers("Can I use 4 1 0, 5 5 5, 9 9 9 9 as your callback number?") == {"4105559999"}
    assert spoken_numbers("Our number is (301) 587-0052.") == {"3015870052"}
    assert spoken_numbers("One moment, I'll check on one or two things.") == set()


def test_callback_fields_are_required(script):
    from vetagent.tools import tool_definitions

    tools = {t["name"]: t for t in tool_definitions(script)}
    # Optional, the flag was left out on every retry, so the message was never recorded.
    for name in ("take_message", "request_appointment"):
        assert {"callback_number", "callback_confirmed"} <= set(tools[name]["input_schema"]["required"])


async def test_agents_own_read_back_counts(pims, script):
    from vetagent.tools import CallState, ToolExecutor

    state = CallState(caller_number="4105559999")
    ex = ToolExecutor(pims, state, script)
    state.add_line("agent", "Can I use the number you're calling from, four one zero, five five five, nine nine nine "
                            "nine, as your callback number?")
    state.add_line("caller", "Yes, that's the best number.")
    text, err = await ex.run("take_message", {"topic": "records", "mailbox": "front_desk", "message": "send records",
                                              "urgency": "routine", "callback_number": "4105559999",
                                              "callback_confirmed": True})
    assert not err, text


async def test_interrupted_read_back_does_not_count(pims, script):
    from vetagent.tools import CallState

    state = CallState(caller_number="4105559999")
    state.add_line("agent", "Is four one zero, five five five, nine nine nine nine [interrupted]")
    assert state.read_back == set()


async def test_repeated_refusal_says_so(pims, script):
    from vetagent.tools import CallState, ToolExecutor

    ex = ToolExecutor(pims, CallState(caller_number="4105550142"), script)
    args = {"topic": "records", "mailbox": "front_desk", "message": "send records", "urgency": "routine",
            "callback_number": "", "callback_confirmed": False}
    first, err1 = await ex.run("take_message", args)
    second, err2 = await ex.run("take_message", args)
    assert err1 and err2 and not first.startswith("You already")
    assert second.startswith("You already made exactly this call") and first in second
