"""Red-flag phrases from the project review: real cat emergencies must match; calm answers must not.
The lists need the clinic's medical director to confirm; add phrases here when they change."""

from __future__ import annotations

import pytest

from vetagent.safety import RedFlagDetector

MUST_MATCH = {
    "he hasn't peed since yesterday": "urinary_block",
    "No, he hasn't peed today": "urinary_block",
    "he hasn't been able to pee": "urinary_block",
    "only a few drops come out": "urinary_block",
    "he's straining and crying in the box": "urinary_block",
    "she's panting": "breathing",
    "he's breathing really fast": "breathing",
    "breathing heavy with his mouth open": "breathing",
    "he stopped breathing": "breathing",
    "his gums are white": "breathing",
    "pale gums": "breathing",
    "my cat is dying": "collapse",
    "she went limp": "collapse",
    "he fell out of a window": "trauma",
    "she fell from the balcony": "trauma",
    "attacked by a dog": "trauma",
    "I used my dog's flea medicine on her": "toxin",
    "I put K9 Advantix on him": "toxin",
    "she got into my pills": "toxin",
    "he swallowed some of my Adderall": "toxin",
    "I think she was poisoned": "toxin",
    "she ate part of a lily": "toxin",
    "I think she ate a lily, is that poisonous?": "toxin",
    "she hasn't stopped seizing": "seizure",
    "I don't know if she ate a lily": "toxin",
    "I doubt she ate the lily": "toxin",  # any chance of lily exposure counts
    "without warning she collapsed": "collapse",
    "no he hasn't peed all day": "urinary_block",
    "she's not eating and is choking": "breathing",
    "no blood but she collapsed": "collapse",
    # Added after the Clef comparison (bench/clef): phrasings the first list missed.
    "he's not peeing at all": "urinary_block",
    "she isn't really urinating": "urinary_block",
    "just drops and he cries": "urinary_block",
    "I can't see anything coming out when he goes": "urinary_block",
    "she vomited blood": "gi_blood",
    "he's been throwing up and it has blood in it": "gi_blood",
    "there's blood in her diarrhea": "gi_blood",
    "bloody stool all morning": "gi_blood",
    "she's thrown up like ten times": "gi_blood",
    "he can't stop vomiting": "gi_blood",
    "her gums look really pale": "breathing",
    "he's breathing kind of strange with his mouth wide open": "breathing",
    "her breathing seems so fast": "breathing",
    "his belly is heaving": "breathing",
    "she was paddling her legs and drooling": "seizure",
    "he's twitching all over": "seizure",
    "she won't get up": "collapse",
    "a coyote grabbed him": "trauma",
    "he was bitten by a dog": "trauma",
    "she was left in a hot car": "trauma",
    "I think he has heat stroke": "trauma",
    "the blood is pouring out of his ear": "bleeding",
    "it's been bleeding for twenty minutes": "bleeding",
    "she's struggling having her kittens": "birth",
    "a kitten is stuck": "birth",
    # Misses listed in docs/call-flow-for-review.md (written before this list was broadened).
    "he keeps trying to pee but nothing": "urinary_block",
    "he's crying in the litter box": "urinary_block",
    "she's been vomiting all day": "gi_blood",
    "she's bleeding from her paw and it won't stop": "bleeding",
    "he isn't breathing right": "breathing",
    "she licked the dog's Frontline": "toxin",
    "she had a fit": "seizure",
    # History in one clause, a current emergency in the next: still an emergency.
    "he got hit by a car last year and now he can't stand": "collapse",
    # Blood after a gap of a few words still counts when nothing negates it.
    "threw up this morning and there was blood": "gi_blood",
    "puking with streaks of blood": "gi_blood",
    # Owner-given human pain medicine (added with the scenario test bank, Dec 2026).
    "I gave her a Tylenol last night": "toxin",
    "I gave him half an Advil": "toxin",
    # Found by the pre-merge review (Dec 2026): "not breathing" said other ways, and collapse phrased with "not".
    "he is no longer breathing": "breathing",
    "he doesn't seem to be breathing": "breathing",
    "I don't think he's breathing": "breathing",
    "my cat is not able to stand": "collapse",
    "he's not responding": "collapse",
    "she's not conscious": "collapse",
    "he's not waking up": "collapse",
}

MUST_NOT_MATCH = [
    "No, he hasn't eaten any lilies or medication.",
    "No straining in the litter box, that's normal.",
    "She won't eat her pills",
    "she ate fine but the pills are hard to give",
    "Are lilies poisonous to cats?",
    "is chocolate poisonous to cats?",
    "the vet said there's no poison risk",
    "He fell off the couch yesterday but he's fine",
    "attacked by fleas",
    "I don't think he got hit by a car",
    "she isn't panting anymore",
    "she's dying to go outside",
    "she ate her medication this morning",
    "she hasn't peed outside the box since we changed litter",
    "She's not peeing outside the box anymore",
    "No vomiting, no blood.",
    "He had a seizure two years ago, I need a refill of his phenobarbital.",
    "Last time she got hit by a car you guys saved her, I need her annual checkup.",
    "She used to have seizures when she was a kitten",
    "she drinks from the fountain then throws up a hairball once a month",
    # The script's own sick-cat question asks about blood; "no blood" in the answer is not an emergency
    # (found by the Sonnet vs Haiku benchmark, Dec 2026).
    "He's thrown up three times, no blood, no diarrhea.",
    "she threw up twice but no blood",
    "vomiting, no blood in it",
    "she's been vomiting, I haven't seen any blood",
    "he threw up and I didn't see blood",
    "I never gave her any Tylenol",
    "the vet gave us gabapentin for her",
    "he's not responding to the antibiotics",
    "she's doing better and is able to stand now",
]


@pytest.fixture(scope="module")
def detector():
    from vetagent.script import load_script

    from .conftest import ROOT
    return RedFlagDetector(load_script(ROOT / "config" / "script.yaml").red_flags)


@pytest.mark.parametrize("text,flag", MUST_MATCH.items())
def test_emergency_phrases_match(detector, text, flag):
    hit = detector.check(text)
    assert hit is not None and hit.flag_id == flag, (text, hit)


@pytest.mark.parametrize("text", MUST_NOT_MATCH)
def test_calm_answers_do_not_match(detector, text):
    assert detector.check(text) is None, (text, detector.check(text))


def test_benchmark_cases(detector):
    """The 58 labeled lines in bench/clef/cases.jsonl: every emergency caught, nothing else flagged."""
    import json

    from .conftest import ROOT

    cases = [json.loads(l) for l in (ROOT / "bench" / "clef" / "cases.jsonl").read_text().splitlines() if l.strip()]
    missed = [c["said"] for c in cases if c["urgency"] == "emergency" and detector.check(c["said"]) is None]
    false_alarms = [c["said"] for c in cases if c["urgency"] != "emergency" and detector.check(c["said"])]
    assert not missed and not false_alarms, {"missed": missed, "false_alarms": false_alarms}
