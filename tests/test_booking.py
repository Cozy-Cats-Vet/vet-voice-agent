"""Booking tools: slot search, pending requests, and every safeguard."""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from vetagent.script import Script
from vetagent.tools import CallState, ToolExecutor, tool_definitions

from .conftest import message, text_block, tool_block
from .test_session import finished, make_session, say

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 17, 10, 0, tzinfo=TZ)  # Thursday 10 AM


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(Script, "now", lambda self: NOW)


async def known_caller(pims, script):
    state = CallState(caller_number="4105550142")
    state.client = (await pims.find_clients_by_phone("4105550142"))[0]
    return state, ToolExecutor(pims, state, script)


def find_args(**kw):
    return {"visit_type": "wellness", "patient_id": "P2001", "urgency": "routine", "part_of_day": "any", **kw}


async def test_find_and_request_slot_creates_pending_request(pims, script):
    state, ex = await known_caller(pims, script)
    text, err = await ex.run("find_slots", find_args(days=["tuesday", "wednesday"], part_of_day="morning"))
    assert not err, text
    assert "S1: Tuesday, December 22 at 9 AM" in text  # next Tuesday morning, mock schedule starts at 9
    # Only two matching days fall within search_days, so the third option is a second Tuesday time.
    assert "S2: Tuesday, December 22 at 9:30 AM" in text
    assert "S3: Wednesday, December 23 at 9 AM" in text
    assert len(state.offered_slots) == 3

    text, err = await ex.run("request_slot", {"slot_id": "S3", "urgency": "routine", "chief_complaint": "annual exam",
                                              "alternative_times": "any Tuesday morning"})
    assert not err and "pending staff approval" in text and "not confirmed" in text
    req = pims.appointment_requests[0]
    assert (req.client_id, req.patient_id, req.type_name) == ("C1001", "P2001", "Wellness exam and vaccines")
    assert req.start == datetime(2026, 12, 23, 9, 0, tzinfo=TZ) and req.alternative_times == "any Tuesday morning"
    assert "needs staff approval" in req.staff_notes and script.clinic.agent_name in req.staff_notes
    assert state.requests[0]["status"] == "pending_staff_approval"
    assert state.offered_slots == {}  # stale ids can't be reused


async def test_respects_lead_time_and_dates(pims, script):
    state, ex = await known_caller(pims, script)
    text, _ = await ex.run("find_slots", find_args())
    assert "S1: Thursday, December 17 at 12 PM" in text  # 10 AM now + 120 min lead
    state.add_line("caller", "Next Tuesday?")
    text, _ = await ex.run("find_slots", find_args(earliest_date="2026-12-22", latest_date="2026-12-22"))
    assert "Tuesday, December 22" in text and "December 23" not in text
    state.add_line("caller", "What about the 28th?")
    text, _ = await ex.run("find_slots", find_args(earliest_date="2026-12-28"))  # past the 10-day horizon
    assert "No dates to search" in text
    state.add_line("caller", "Or the 1st?")
    text, err = await ex.run("find_slots", find_args(latest_date="2026-12-01"))
    assert not err and "No dates to search" in text


async def test_slot_taken_between_offer_and_request(pims, script):
    state, ex = await known_caller(pims, script)
    await ex.run("find_slots", find_args())
    pims.taken.add(state.offered_slots["S1"]["slot"].start)  # someone else got it
    text, err = await ex.run("request_slot", {"slot_id": "S1", "urgency": "routine", "chief_complaint": "exam"})
    assert err and "just taken" in text and not pims.appointment_requests


@pytest.mark.parametrize(
    "setup,args,expect",
    [
        ("unknown_caller", {}, "clients found in the records"),
        (None, {"patient_id": "P9999"}, "isn't on this client's file"),
        (None, {"urgency": "same_day"}, "Same-day problems aren't self-booked"),
        (None, {"urgency": "emergency"}, "emergency"),
        ("red_flag", {}, "emergency"),
        ("state_same_day", {}, "Same-day"),
        ("booking_off", {}, "Booking is turned off"),
        ("not_allowed_type", {"visit_type": "surgery"}, "can't be requested by phone"),
        ("species", {}, "only sees cats, not a rabbit"),
    ],
)
async def test_safeguards(pims, script, setup, args, expect):
    state, ex = await known_caller(pims, script)
    if setup == "unknown_caller":
        state.client = None
    elif setup == "red_flag":
        state.red_flags.append("toxin")
    elif setup == "state_same_day":
        state.note_urgency("same_day")  # e.g. an earlier take_message marked it same-day
    elif setup == "booking_off":
        script.booking.enabled = False
    elif setup == "species":
        state.client.patients[0].species = "rabbit"
    text, err = await ex.run("find_slots", find_args(**args))
    assert err and expect in text, text
    assert not state.offered_slots


async def test_one_request_per_pet_and_guard_rechecked_at_request(pims, script):
    state, ex = await known_caller(pims, script)
    await ex.run("find_slots", find_args())
    state.red_flags.append("seizure")  # an emergency came up after the times were offered
    text, err = await ex.run("request_slot", {"slot_id": "S1", "urgency": "routine", "chief_complaint": "exam"})
    assert err and "emergency" in text and not pims.appointment_requests

    state.red_flags.clear()
    await ex.run("find_slots", find_args())
    await ex.run("request_slot", {"slot_id": "S1", "urgency": "routine", "chief_complaint": "exam"})
    text, err = await ex.run("find_slots", find_args())
    assert err and "already requested for Biscuit" in text


async def test_bad_slot_id(pims, script):
    state, ex = await known_caller(pims, script)
    text, err = await ex.run("request_slot", {"slot_id": "S7", "urgency": "routine", "chief_complaint": "exam"})
    assert err and "Call find_slots again" in text


def test_booking_tools_follow_script(script):
    names = [t["name"] for t in tool_definitions(script)]
    assert names[-2:] == ["find_slots", "request_slot"]
    find = next(t for t in tool_definitions(script) if t["name"] == "find_slots")
    assert find["input_schema"]["properties"]["visit_type"]["enum"] == ["wellness", "recheck", "minor_sick", "dental_consult"]
    assert "<booking>" in script.render_system_prompt()
    script.booking.enabled = False
    assert "find_slots" not in [t["name"] for t in tool_definitions(script)]
    assert "<booking>" not in script.render_system_prompt()


async def test_booking_in_a_call(settings, script, pims, fake_claude_factory):
    claude = fake_claude_factory(
        [
            message(text_block("Let me check."), tool_block("find_slots", find_args(days=["tuesday"], part_of_day="morning"))),
            message(text_block("I have Tuesday at nine or nine thirty. Which works?")),
            message(
                text_block("I've requested Tuesday at nine. The team will confirm by phone or text."),
                tool_block("request_slot", {"slot_id": "S1", "urgency": "routine", "chief_complaint": "annual exam"}, id="tu_2"),
            ),
            message(text_block("Anything else?")),
        ]
    )
    session, stt, tts, control = make_session(settings, script, pims, claude)
    await session.start()
    await say(stt, "Biscuit needs his checkup, Tuesday morning if possible")
    await say(stt, "Nine is great")
    await asyncio.sleep(0.05)
    tool_result = claude.requests[1]["messages"][-1]["content"][0]
    assert tool_result["type"] == "tool_result" and "S1: Tuesday, December 22 at 9 AM" in tool_result["content"]
    assert pims.appointment_requests[0].start == datetime(2026, 12, 22, 9, 0, tzinfo=TZ)
    await session.caller_hung_up()
    comm = pims.communications[0]
    assert comm.patient_ids == ["P2001"]
    assert comm.requests[0]["type"] == "booking" and comm.requests[0]["urgency"] == "routine" and comm.requests[0]["status"] == "pending_staff_approval"


# ---- same-day problems go to staff ------------------------------------------------

SAME_DAY = {"patient_name": "Biscuit", "patient_id": "P2001", "species": "cat", "visit_type": "sick visit",
            "urgency": "same_day", "preferred_times": "this afternoon", "notes": "vomited 3 times", "new_client": False}


async def _matched_executor(script, pims):
    state = CallState(caller_number="4105550142")
    state.client = (await pims.find_clients_by_phone("4105550142"))[0]
    return ToolExecutor(pims, state, script), state


async def test_same_day_request_while_open_says_transfer(script, pims):
    ex, state = await _matched_executor(script, pims)  # fixed clock: Thursday 10 AM, open
    text, err = await ex.run("request_appointment", SAME_DAY)
    assert err and "transfer_to_staff with urgency same_day" in text and state.requests == []


async def test_same_day_closed_or_after_failed_transfer_says_message(script, pims, monkeypatch):
    ex, state = await _matched_executor(script, pims)
    state.transfer_failed = True  # nobody answered while open: try again or an urgent message, the caller's choice
    text, err = await ex.run("request_appointment", SAME_DAY)
    assert err and "Nobody answered" in text and "transfer_to_staff with urgency same_day" in text
    assert "take_message with urgency same_day" in text
    monkeypatch.setattr(Script, "now", lambda self: datetime(2026, 12, 20, 10, 0, tzinfo=ZoneInfo("America/New_York")))
    state.transfer_failed = False
    text, err = await ex.run("request_appointment", SAME_DAY)
    assert err and "the clinic is closed" in text


async def test_earlier_same_day_urgency_blocks_routine_request(script, pims):
    # Urgency never goes down on a call: a later "routine" request still counts as same-day.
    ex, state = await _matched_executor(script, pims)
    state.note_urgency("same_day")
    _, err = await ex.run("request_appointment", {**SAME_DAY, "urgency": "routine"})
    assert err and state.requests == []


def test_prompt_same_day_wording(script):
    prompt = script.render_system_prompt()
    assert "call transfer_to_staff with urgency same_day" in prompt
    assert "should be seen today, I'll connect you with our team now" in prompt


async def test_no_match_offers_nearest_times_instead_of_nothing(pims, script):
    # An empty answer made the model search again and again in silence (Sonnet vs Haiku benchmark, Dec 2026).
    state, ex = await known_caller(pims, script)
    text, err = await ex.run("find_slots", find_args(days=["sunday"]))
    assert not err, text
    assert "Nothing open matches" in text and "don't search again" in text
    assert "S1: Thursday, December 17 at 12 PM" in text and len(state.offered_slots) == 3


async def test_nothing_in_window_says_request_appointment(pims, script, monkeypatch):
    async def fully_booked(*args):
        return []

    monkeypatch.setattr(pims, "find_open_slots", fully_booked)
    state, ex = await known_caller(pims, script)
    text, err = await ex.run("find_slots", find_args())
    assert "request_appointment" in text and state.offered_slots == {}


async def test_same_search_twice_says_offer_these(pims, script):
    # Live run, Dec 2026: the identical search was repeated 8 to 11 times in one call.
    state, ex = await known_caller(pims, script)
    first, _ = await ex.run("find_slots", find_args(days=[], part_of_day="morning"))
    again, err = await ex.run("find_slots", find_args(days=[], part_of_day="morning"))
    assert not err and again.startswith("Same search as before") and "S1: " in again and "Offer these" in again
    state.add_line("caller", "Tuesday would be better.")
    other, _ = await ex.run("find_slots", find_args(days=["tuesday"], part_of_day="morning"))
    assert other.startswith("Open times") and "Tuesday" in other


async def test_third_search_in_one_turn_is_not_run(pims, script):
    # Live run, Dec 2026 (lump, "any afternoon next week"): 8-11 searches in a row with slightly different filters.
    state, ex = await known_caller(pims, script)
    await ex.run("find_slots", find_args(days=[], part_of_day="afternoon"))
    await ex.run("find_slots", find_args(days=["monday"], part_of_day="afternoon"))
    third, err = await ex.run("find_slots", find_args(days=["tuesday"], part_of_day="afternoon"))
    assert not err and third.startswith("Not searched") and "S1: " in third and "Offer these" in third
    state.add_line("caller", "Wednesday afternoon, then.")
    fresh, _ = await ex.run("find_slots", find_args(days=["wednesday"], part_of_day="afternoon"))
    assert fresh.startswith("Open times") or fresh.startswith("Nothing open")


async def test_third_search_with_nothing_offered_is_refused(pims, script, monkeypatch):
    async def fully_booked(*args):
        return []

    monkeypatch.setattr(pims, "find_open_slots", fully_booked)
    state, ex = await known_caller(pims, script)
    await ex.run("find_slots", find_args(days=[]))
    await ex.run("find_slots", find_args(days=["monday"]))
    third, err = await ex.run("find_slots", find_args(days=["friday"]))
    assert err and "request_appointment" in third


def test_days_is_required(script):
    tools = {t["name"]: t for t in tool_definitions(script)}
    assert "days" in tools["find_slots"]["input_schema"]["required"]
