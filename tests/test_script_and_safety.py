from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from vetagent.llm import SentenceSplitter
from vetagent.safety import RedFlagDetector

TZ = ZoneInfo("America/New_York")


def test_prompt_is_deterministic_and_complete(script):
    a, b = script.render_system_prompt(), script.render_system_prompt()
    assert a == b  # byte-identical -> cacheable
    for flow in script.flows:
        assert f'<flow id="{flow.id}"' in a
    assert "Never diagnose" in a
    assert script.clinic.emergency_referral in a


@pytest.mark.parametrize(
    "when,expected",
    [
        (datetime(2026, 12, 17, 17, 15, tzinfo=TZ), True),  # Thursday, open until 5:30 PM
        (datetime(2026, 12, 17, 17, 30, tzinfo=TZ), False),  # closes at 5:30 PM sharp
        (datetime(2026, 12, 18, 18, 30, tzinfo=TZ), False),  # Friday evening
        (datetime(2026, 12, 19, 11, 0, tzinfo=TZ), False),  # Saturday closed
        (datetime(2026, 12, 20, 11, 0, tzinfo=TZ), False),  # Sunday closed
        (datetime(2026, 12, 21, 7, 59, tzinfo=TZ), False),  # Monday before opening
    ],
)
def test_is_open(script, when, expected):
    assert script.is_open(when) is expected


def test_greeting_fill(script):
    text = script.fill(script.greeting.known_caller, client_first_name="Dana")
    assert "Cozy Cats Vet" in text and "Dana" in text and "{" not in text


@pytest.mark.parametrize(
    "utterance,flag",
    [
        ("My cat just ate a whole bar of chocolate", "toxin"),
        ("she licked some lily pollen off her fur", "toxin"),
        ("I put dog flea drops on him by mistake", "toxin"),
        ("we've been diffusing essential oils and she licked some essential oil", "toxin"),
        ("I think he swallowed some string", "string"),
        ("there's thread hanging out of her mouth", "string"),
        ("he keeps going back to the litter box", "urinary_block"),
        ("her back legs are dragging and she's crying", "hind_limb"),
        ("my cat is breathing with her mouth open", "breathing"),
        ("he started panting after playing", "breathing"),
        ("she's having a seizure right now", "seizure"),
        ("he got hit by a car", "trauma"),
        ("My cat is straining to pee and nothing comes out", "urinary_block"),
        ("he can't breathe", "breathing"),
        ("I think my kitten ate my ibuprofen", "toxin"),
    ],
)
def test_red_flags_match(script, utterance, flag):
    hit = RedFlagDetector(script.red_flags).check(utterance)
    assert hit is not None and hit.flag_id == flag


@pytest.mark.parametrize(
    "utterance",
    [
        "I'd like to book a wellness exam for Biscuit",
        "He's not having a seizure, just shaking when it thunders",
        "Can I get a refill of his Apoquel?",
        "She uses the litter box fine, I just need her vaccines",
        "He's not panting, just purring loudly",
    ],
)
def test_red_flags_ignore_normal_and_negated(script, utterance):
    assert RedFlagDetector(script.red_flags).check(utterance) is None


def test_sentence_splitter_streams_sentences():
    sp = SentenceSplitter()
    out = []
    for chunk in ["Thanks, Da", "na. I can help with that. Wh", "ich pet is it", "?"]:
        out += sp.push(chunk)
    out.append(sp.flush())
    assert out == ["Thanks, Dana.", "I can help with that.", "Which pet is it?"]


def test_prompt_has_decision_rules_phrases_and_examples(script):
    prompt = script.render_system_prompt()
    assert "<decision_rules>" in prompt and "1. Choose a flow" in prompt
    assert "never lower it" in prompt
    assert '"I\'ve passed your message to our team, and they\'ll call you back [when' in prompt
    assert '<example title="Sick cat, same day">' in prompt
    # The example asks the sick-cat questions in the flow's order.
    flow = [q.id for q in next(f for f in script.flows if f.id == "sick_or_injured").questions]
    keyword = {"onset": "When did it start", "eating_drinking": "eating and drinking", "litter_box": "litter box",
               "gi": "vomiting or diarrhea", "energy": "energy", "toxins": "got into something"}
    assert [q for q in flow if q in keyword] == list(keyword)  # same order as the flow
    example = script.examples[0].exchange
    positions = [example.find(k) for k in keyword.values()]
    assert -1 not in positions and positions == sorted(positions), positions


def test_cancel_and_reschedule_go_to_a_person(script):
    """The clinic's rule: cancellations and reschedules are handled by staff (transfer while open, else a message)."""
    ids = [f.id for f in script.flows]
    assert "change_appointment" in ids
    assert ids.index("change_appointment") < ids.index("appointment")  # the first matching flow wins
    flow = next(f for f in script.flows if f.id == "change_appointment")
    assert "transfer_to_staff" in flow.completion and "take a" in flow.completion and "message" in flow.completion
    assert "Don't cancel, move or book anything yourself" in flow.completion
