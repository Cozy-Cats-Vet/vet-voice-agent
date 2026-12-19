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
