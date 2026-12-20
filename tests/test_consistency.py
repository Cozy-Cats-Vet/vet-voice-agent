"""The consistency runner, driven by a scripted fake Claude (the real check needs an API key)."""

from __future__ import annotations

import itertools

from vetagent.consistency import FIELDS, Scenario, check, format_report, load_scenarios

from .conftest import ROOT, FakeClaude, message, text_block, tool_block

END = {"flow": "general", "urgency": "routine", "summary": "s", "answers": []}


def message_flow():
    return [
        message(text_block("Sure, what's the message?")),
        message(text_block("I've passed your message to our team, and someone will call you back."),
                tool_block("take_message", {"topic": "records", "message": "send records", "urgency": "routine",
                                            "callback_number": "", "callback_confirmed": False})),
        message(text_block("Is four one zero, five five five, zero one four two the best number to reach you?")),
        message(text_block("Done."), tool_block("take_message", {
            "topic": "records", "message": "send records", "urgency": "routine", "callback_number": "",
            "callback_confirmed": True}, id="tu_2")),
        message(text_block("Anything else?")),
        message(text_block("Goodbye!"), tool_block("end_call", END, id="tu_3")),
    ]


def transfer_flow():
    return [
        message(text_block("Let me connect you."), tool_block("transfer_to_staff", {"reason": "records", "urgency": "routine"})),
    ]


SCENARIO = Scenario(
    id="records", at="2026-12-17T10:00", caller="4105550142",
    turns=["Yes, it's Dana.", "I need Biscuit's records sent to a new groomer.", "Yes, that number is fine.", "No, that's all."],
    expect={"flow": "general", "outcome": "ended", "requests": ["message:routine"]},
)


async def test_same_replies_every_run_is_consistent(settings, script):
    summaries, raw = await check([SCENARIO], settings, runs=3, script_loader=lambda: script.model_copy(),
                                 llm_factory=lambda: FakeClaude(message_flow()))
    s = summaries[0]
    assert s["consistent"] and s["as_expected"], format_report(summaries)
    assert s["fields"]["tools"]["most_common"] == '["take_message!", "take_message", "end_call"]'
    assert len(raw["records"]) == 3 and raw["records"][0]["transcript"][0][0] == "agent"
    assert "1/1 scenarios gave the same decisions" in format_report(summaries)


async def test_varying_replies_are_reported(settings, script):
    flows = itertools.cycle([message_flow, transfer_flow])
    summaries, _ = await check([SCENARIO], settings, runs=4, script_loader=lambda: script.model_copy(),
                               llm_factory=lambda: FakeClaude(next(flows)()), parallel=1)
    s = summaries[0]
    assert not s["consistent"] and not s["as_expected"]
    assert s["fields"]["outcome"]["agreement"] == 0.5
    assert s["fields"]["outcome"]["values"] == {"ended": 2, "transferred": 2}
    report = format_report(summaries)
    assert "VARIES, NOT AS EXPECTED" in report and "*outcome" in report


async def test_red_flag_and_pinned_clock(settings, script):
    # Red flags are handled in code: no model call. The pinned clock decides transfer vs referral.
    open_now = Scenario(id="open", at="2026-12-17T10:00", turns=["My cat chewed on a lily!"])
    closed = Scenario(id="closed", at="2026-12-20T10:00", turns=["My cat chewed on a lily!"])
    summaries, _ = await check([open_now, closed], settings, runs=2, script_loader=lambda: script.model_copy(),
                               llm_factory=lambda: FakeClaude([]))
    by_id = {s["id"]: s["fields"] for s in summaries}
    assert by_id["open"]["outcome"]["most_common"] == "transferred"
    assert by_id["closed"]["outcome"]["most_common"] == "still talking"  # referral given, caller still on the line
    assert by_id["open"]["red_flags"]["most_common"] == '["toxin"]'


async def test_keypad_turns(settings, script):
    sc = Scenario(id="keys", at="2026-12-17T10:00", caller="6000", turns=["/keys 4435550199"])
    summaries, raw = await check([sc], settings, runs=1, script_loader=lambda: script.model_copy(),
                                 llm_factory=lambda: FakeClaude([]))
    said = [t for who, t in raw["keys"][0]["transcript"] if who == "agent"]
    assert said[-1] == "I have four four three, five five five, zero one nine nine. Is that right?"


def test_starter_scenarios_are_valid():
    scenarios = load_scenarios(ROOT / "config" / "scenarios.yaml")
    ids = [s.id for s in scenarios]
    assert len(ids) == len(set(ids)) >= 8
    for s in scenarios:
        assert set(s.expect) <= set(FIELDS), s.id


async def test_voice_message_scenario_runs(settings, script):
    def flow():
        voice = tool_block("record_voice_message", {"about": "thyroid"}, id="tu_v")
        msg = {"topic": "thyroid", "mailbox": "medical", "message": "dose question", "urgency": "routine"}
        return [
            message(voice),
            message(text_block("Thanks. Anything to add?")),
            message(tool_block("take_message", msg)),
            message(text_block("Is four one zero, five five five, zero one four two the best number to reach you?")),
            message(tool_block("take_message", {**msg, "callback_confirmed": True}, id="tu_2")),
            message(text_block("Goodbye!"), tool_block("end_call", END, id="tu_3")),
        ]

    [scenario] = [s for s in load_scenarios(ROOT / "config" / "scenarios.yaml") if s.id == "voice_message"]
    summaries, raw = await check([scenario], settings, runs=2, script_loader=lambda: script.model_copy(deep=True),
                                 llm_factory=lambda: FakeClaude(flow()))
    s = summaries[0]
    assert s["as_expected"], s
    assert s["fields"]["tools"]["most_common"] == (
        '["record_voice_message", "take_message!", "take_message", "end_call"]')



async def test_scripted_line_ends_a_voice_message_like_a_pause(settings, script):
    # Live run, Dec 2026 (msg_withheld_number): with no pause between scripted lines, every later line went into
    # one voice message and the agent never got to ask for the callback number.
    def flow():
        return [
            message(tool_block("record_voice_message", {"about": "cat food"}, id="tu_v")),
            message(text_block("Thanks, Sam. What's the best number to reach you?")),
            message(text_block("Got it.")),
        ]

    sc = Scenario(id="vm", at="2026-12-17T10:00", caller="", turns=[
        "I'd like to leave a message for the front desk.",
        "My name is Sam Lee. I ordered a bag of the urinary diet for my cat Toby.",
        "It's 301-555-0177.",
    ])
    _, raw = await check([sc], settings, runs=1, script_loader=lambda: script.model_copy(deep=True),
                         llm_factory=lambda: FakeClaude(flow()))
    said = [t for who, t in raw["vm"][0]["transcript"] if who == "agent"]
    assert "What's the best number" in " ".join(said)  # the agent got a turn after the voice message
    assert said[-1] == "Got it."  # and the number was said to the agent, not added to the voice message

# ---- the scenario test bank (config/scenarios.yaml) ---------------------------------------------------------------

def test_bank_size_and_tags():
    scenarios = load_scenarios(ROOT / "config" / "scenarios.yaml")
    assert len(scenarios) >= 55
    tags = {t for s in scenarios for t in s.tags}
    for needed in ("emergency", "model_only", "negation", "same_day", "lunch", "holiday", "weekend", "transfer_fails",
                   "person", "end_of_life", "cats_only", "proxy", "new_client"):
        assert needed in tags, needed


def test_bank_red_flags_match_the_phrase_list():
    """Free check, no Claude: where a scenario expects red flags, the phrase list fires on its caller lines,
    and where it expects none, it fires on none. A red-flag edit that breaks a scenario fails here first."""
    from vetagent.safety import RedFlagDetector
    from vetagent.script import load_script

    detector = RedFlagDetector(load_script(ROOT / "config" / "script.yaml").red_flags)
    for sc in load_scenarios(ROOT / "config" / "scenarios.yaml"):
        if "red_flags" not in sc.expect:
            continue
        fired = sorted({h.flag_id for t in sc.turns if not t.startswith("/") and (h := detector.check(t))})
        assert fired == sorted(sc.expect["red_flags"]), (sc.id, fired)


def test_includes_and_excludes_rules():
    sc = Scenario(id="x", at="2026-12-17T10:00", turns=[], includes={"tools": ["take_message"]},
                  excludes={"outcome": ["transferred"], "tools": ["find_slots"]})
    ok = {"flow": "", "urgency": "routine", "outcome": "ended", "tools": ["take_message!", "take_message"],
          "requests": [], "red_flags": []}
    assert sc.check_run(ok) == []
    bad = {**ok, "outcome": "transferred", "tools": ["take_message!", "find_slots"]}
    assert sc.check_run(bad) == ["tools lacks take_message", "outcome has transferred", "tools has find_slots"]


def test_rule_fields_are_checked():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Scenario(id="x", at="2026-12-17T10:00", turns=[], excludes={"outcomes": ["transferred"]})
    with pytest.raises(ValidationError):
        Scenario(id="x", at="2026-12-17T10:00", turns=[], includes={"outcome": ["ended"]})


async def test_broken_rule_fails_the_scenario(settings, script):
    sc = Scenario(id="r", at="2026-12-17T10:00", caller="4105550142", turns=["Hi"],
                  excludes={"outcome": ["still talking"]})
    summaries, _ = await check([sc], settings, runs=2, script_loader=lambda: script.model_copy(),
                               llm_factory=lambda: FakeClaude([message(text_block("Hello!"))]))
    s = summaries[0]
    assert not s["as_expected"] and s["rules_broken"] == {"outcome has still talking": 2}
    assert "*rule       outcome has still talking (in 2 of 2 runs)" in format_report(summaries)
