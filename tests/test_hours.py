"""Holidays and the lunch break: open / lunch / closed, next opening time, and who gets transferred when."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml
from pydantic import ValidationError

from vetagent import script_edit
from vetagent.script import Script
from vetagent.tools import CallState, ToolExecutor

from .conftest import ROOT, message, text_block
from .test_session import make_session, say

TZ = ZoneInfo("America/New_York")


def at(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=TZ)


MON_LUNCH = at(2026, 12, 21, 12, 30)  # Monday
MON_MORNING = at(2026, 12, 21, 10, 0)
CHRISTMAS = at(2026, 12, 25, 10, 0)  # a Friday: normally open


@pytest.mark.parametrize(
    "when,expected",
    [
        (at(2026, 12, 21, 11, 59), "open"),
        (at(2026, 12, 21, 12, 0), "lunch"),
        (at(2026, 12, 21, 12, 59), "lunch"),
        (at(2026, 12, 21, 13, 0), "open"),
        (at(2026, 12, 17, 12, 15), "lunch"),  # Thursday has lunch too
        (at(2026, 12, 21, 17, 29), "open"),  # open until 5:30 PM
        (at(2026, 12, 21, 17, 30), "closed"),
        (at(2026, 12, 19, 11, 30), "closed"),  # Saturday closed all day
        (at(2026, 12, 19, 12, 15), "closed"),  # no lunch break on a closed day
        (at(2026, 12, 25, 10, 0), "closed"),  # Christmas Day
        (at(2026, 12, 25, 12, 30), "closed"),  # holiday beats lunch
        (at(2027, 1, 1, 10, 0), "closed"),  # New Year's Day (a Friday)
        (at(2026, 12, 24, 17, 0), "open"),  # Christmas Eve (a Thursday) is a normal day
        (at(2026, 12, 28, 9, 0), "open"),  # the Monday after
    ],
)
def test_status(clinic_script, when, expected):
    s = clinic_script
    assert s.status(when) == expected
    assert s.is_open(when) is (expected != "closed")  # lunch counts as open (emergencies still transfer)
    assert s.at_lunch(when) is (expected == "lunch")


def test_holidays_as_written(clinic_script):
    assert [(h.date, h.name) for h in clinic_script.clinic.holidays] == [
        ("12-25", "Christmas Day"), ("01-01", "New Year's Day")]
    assert clinic_script.holiday(date(2031, 12, 25)).name == "Christmas Day"  # every year
    assert clinic_script.holiday(date(2026, 12, 24)) is None


def _with_clinic(**changes) -> Script:
    data = yaml.safe_load((ROOT / "config" / "script.yaml").read_text())
    data["clinic"].update(changes)
    return Script.model_validate(data)


def test_full_date_holiday_is_that_year_only():
    # Unquoted in YAML, 2026-11-26 arrives as a date; quoted, as text. Both work.
    s = _with_clinic(holidays=[{"date": date(2026, 11, 26), "name": "Thanksgiving"}, {"date": "12-25"}])
    assert s.status(at(2026, 11, 26, 10)) == "closed"
    assert s.status(at(2027, 11, 26, 10)) == "open"
    assert s.holiday(date(2026, 12, 25)).name == ""


@pytest.mark.parametrize("bad", ["12/25", "Dec 25", "13-01", "02-30", "2026-02-29"])
def test_bad_holiday_dates_are_refused(bad):
    with pytest.raises(ValidationError):
        _with_clinic(holidays=[{"date": bad}])


def test_bad_lunch_break_is_refused():
    with pytest.raises(ValidationError):
        _with_clinic(lunch_break={"start": "1:00 PM", "end": "12:00 PM"})
    with pytest.raises(ValidationError):
        _with_clinic(lunch_break={"start": "noon", "end": "1:00 PM"})


def test_no_lunch_break_configured():
    s = _with_clinic(lunch_break=None)
    assert s.status(MON_LUNCH) == "open"


@pytest.mark.parametrize(
    "when,expected",
    [
        (at(2026, 12, 24, 18, 0), "on Monday at 8 AM"),  # Thu evening -> Fri 25th holiday, weekend closed -> Mon 28th
        (at(2027, 12, 24, 19, 0), "on Monday at 8 AM"),  # Fri evening -> Sat 25th holiday, Sun closed -> Mon 27th
        (at(2026, 12, 31, 18, 0), "on Monday at 8 AM"),  # Thu evening -> Fri Jan 1 holiday -> Mon Jan 4
        (at(2026, 12, 25, 7, 0), "on Monday at 8 AM"),  # early on Christmas morning (a Friday)
        (at(2026, 12, 21, 12, 15), "today at 1 PM"),  # at lunch: back after lunch
        (at(2026, 12, 21, 7, 0), "today at 8 AM"),
        (at(2026, 12, 19, 12, 30), "on Monday at 8 AM"),  # Saturday
    ],
)
def test_next_open_skips_holidays_and_lunch(clinic_script, when, expected):
    assert clinic_script.next_open_phrase(when) == expected


def test_lunch_wording_is_filled(clinic_script):
    s = clinic_script
    s.set_clock(MON_LUNCH)
    assert s.say(s.messages.callback_at_lunch) == "after lunch, once we're back at 1 PM"
    assert "back at 1 PM" in s.say(s.clinic.lunch_break.say_when_transfer_requested)
    prompt = s.render_system_prompt()
    assert "Lunch break: 12:00 PM to 1:00 PM" in prompt and "Christmas Day (12-25)" in prompt
    assert '"after lunch, once we\'re back at 1 PM" during the lunch break' in prompt
    assert prompt == s.render_system_prompt()  # still byte-identical for the prompt cache


# ---- transfer decisions --------------------------------------------------------


def executor(s, pims, when):
    s.set_clock(when)
    return ToolExecutor(pims, CallState(caller_number="4105550142"), s)


@pytest.mark.parametrize("urgency", ["routine", "same_day"])
async def test_lunch_only_emergencies_transfer(clinic_script, pims, urgency):
    ex = executor(clinic_script, pims, MON_LUNCH)
    text, err = await ex.run("transfer_to_staff", {"reason": "wants a person", "urgency": urgency})
    assert err and "lunch break" in text and "back at 1 PM" in text
    assert ex.state.transfer is None
    assert ("urgency same_day" in text) is (urgency == "same_day")


async def test_lunch_emergency_still_transfers(clinic_script, pims):
    ex = executor(clinic_script, pims, MON_LUNCH)
    text, err = await ex.run("transfer_to_staff", {"reason": "lily", "urgency": "emergency"})
    assert not err and ex.state.transfer["urgency"] == "emergency"


async def test_open_hours_transfer_as_before(clinic_script, pims):
    ex = executor(clinic_script, pims, MON_MORNING)
    _, err = await ex.run("transfer_to_staff", {"reason": "wants a person", "urgency": "routine"})
    assert not err and ex.state.transfer


async def test_lunch_same_day_becomes_a_message(clinic_script, pims):
    ex = executor(clinic_script, pims, MON_LUNCH)
    text, err = await ex.run("request_appointment", {
        "patient_name": "Biscuit", "species": "cat", "visit_type": "sick visit", "urgency": "same_day",
        "preferred_times": "today", "notes": "not eating since yesterday", "new_client": False})
    assert err and "lunch break" in text and "take_message with urgency same_day" in text
    assert "after lunch, once we're back at 1 PM" in text and "transfer_to_staff" not in text


async def test_holiday_behaves_as_closed(clinic_script, pims):
    ex = executor(clinic_script, pims, CHRISTMAS)
    text, err = await ex.run("transfer_to_staff", {"reason": "wants a person", "urgency": "routine"})
    assert err and "gone home" in text and "on Monday at 8 AM" in text
    text, err = await ex.run("transfer_to_staff", {"reason": "seizure", "urgency": "emergency"})
    assert err and "emergency referral" in text
    assert ex.state.transfer is None


# ---- whole calls -------------------------------------------------------------


async def test_red_flag_at_lunch_transfers(settings, clinic_script, pims, fake_claude_factory):
    clinic_script.set_clock(MON_LUNCH)
    claude = fake_claude_factory([])  # the model must not be called
    session, stt, tts, control = make_session(settings, clinic_script, pims, claude)
    await session.start()
    await say(stt, "My cat just chewed on a lily from the bouquet")
    await asyncio.wait_for(session.wait_finished(), timeout=5)
    assert control.transfers == ["sip:6000@pbx"] and "connecting you" in tts.spoken[-1]


async def test_red_flag_at_lunch_nobody_answers_takes_an_urgent_message(settings, clinic_script, pims,
                                                                         fake_claude_factory):
    # The clinic's rule: never send a caller to an emergency hospital during lunch. An urgent message instead.
    clinic_script.set_clock(MON_LUNCH)
    claude = fake_claude_factory([message(text_block("What's your cat's name, and what's the best number?"))])
    session, stt, tts, control = make_session(settings, clinic_script, pims, claude, transfer_ok=False)
    await session.start()
    await say(stt, "She's having a seizure")
    await asyncio.sleep(0.1)
    assert control.transfers
    spoken = " ".join(tts.spoken)
    assert "I'll take an urgent message" in spoken
    assert "emergency animal hospital" not in spoken and "slash emergencies" not in spoken
    await say(stt, "Her name is Luna")
    await asyncio.sleep(0.1)
    note = " ".join(str(m.get("content")) for m in claude.requests[0]["messages"])
    assert "take_message" in note and "urgency emergency" in note and "lunch" in note
    await session.caller_hung_up()


async def test_lunch_lines_never_refer_to_an_emergency_hospital(clinic_script):
    clinic_script.set_clock(MON_LUNCH)
    fb, er = clinic_script.fallbacks, clinic_script.emergency_response
    for line in (fb.trouble_lunch, fb.cant_help_lunch, fb.nobody_available_lunch, er.say_when_transfer_fails_lunch):
        said = clinic_script.say(line)
        assert "hospital" not in said and "slash emergencies" not in said and "{" not in said
    assert "During the lunch break never tell the caller to go to an emergency hospital" in (
        clinic_script.render_system_prompt())


async def test_lunch_same_day_message_doesnt_send_them_to_a_hospital(clinic_script, pims):
    ex = executor(clinic_script, pims, MON_LUNCH)
    text, err = await ex.run("request_appointment", {
        "patient_name": "Biscuit", "species": "cat", "visit_type": "sick visit", "urgency": "same_day",
        "preferred_times": "today", "notes": "not eating since yesterday", "new_client": False})
    assert err and "Don't send them to an emergency hospital" in text and "should go to the emergency" not in text


async def test_red_flag_on_holiday_gives_referral(settings, clinic_script, pims, fake_claude_factory):
    clinic_script.set_clock(CHRISTMAS)
    claude = fake_claude_factory([])
    session, stt, tts, control = make_session(settings, clinic_script, pims, claude)
    await session.start()
    await say(stt, "She's having a seizure")
    assert "we're closed right now" in tts.spoken[-1] and not control.transfers
    await session.caller_hung_up()


@pytest.mark.parametrize(
    "when,expect,absent",
    [
        (MON_LUNCH, "lunch break until 1 PM", "The clinic next opens"),
        (CHRISTMAS, "closed all day today for Christmas Day", "lunch break"),
        (MON_MORNING, "open (today's hours", "lunch break"),
    ],
)
async def test_call_context_says_open_lunch_or_closed(settings, clinic_script, pims, fake_claude_factory,
                                                      when, expect, absent):
    clinic_script.set_clock(when)
    claude = fake_claude_factory([message(text_block("Sure."))])
    session, stt, tts, control = make_session(settings, clinic_script, pims, claude)
    await session.start()
    await say(stt, "Hi there")
    context = claude.requests[0]["messages"][0]["content"]
    context = context if isinstance(context, str) else " ".join(b["text"] for b in context)
    assert expect in context and absent not in context
    if when == CHRISTMAS:
        assert "The clinic next opens: on Monday at 8 AM" in context
    await session.caller_hung_up()


async def test_assistant_trouble_at_lunch_takes_a_message(settings, clinic_script, pims, fake_claude_factory):
    clinic_script.set_clock(MON_LUNCH)
    claude = fake_claude_factory([message(stop_reason="refusal")])
    session, stt, tts, control = make_session(settings, clinic_script, pims, claude)
    await session.start()
    await say(stt, "something odd")
    assert "lunch break" in tts.spoken[-2] and "back at 1 PM" in tts.spoken[-2]
    assert tts.spoken[-1] == clinic_script.messages.start_say and not control.transfers
    await session.caller_hung_up()


# ---- script editor -------------------------------------------------------------


def test_editor_accepts_the_new_sections():
    text = (ROOT / "config" / "script.yaml").read_text()
    result = script_edit.check(text)
    assert result.ok, result.errors


@pytest.mark.parametrize(
    "old,new,error",
    [
        ('    start: "12:00 PM"', '    strat: "12:00 PM"', "clinic > lunch_break > strat"),
        ('      name: "Christmas Day"', '      nmae: "Christmas Day"', "clinic > holidays > 1 > nmae"),
        ('    - date: "12-25"', '    - date: "25/12"', "clinic > holidays > 0 > date"),
        ('    end: "1:00 PM"', '    end: "11:00 AM"', "lunch break must end after it starts"),
    ],
)
def test_editor_refuses_bad_lunch_or_holiday(old, new, error):
    text = (ROOT / "config" / "script.yaml").read_text()
    assert text.count(old) == 1
    result = script_edit.check(text.replace(old, new))
    assert not result.ok and any(error in e for e in result.errors), result.errors
