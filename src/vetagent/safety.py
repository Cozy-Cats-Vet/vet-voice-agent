"""Deterministic red-flag detection, run on every caller utterance before the LLM.

This is a safety net, not the primary triage: the model also classifies urgency.
The point is that an obvious emergency phrase never depends on the model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .script import RedFlag

# Words that negate a red flag just before it ("he's not choking", "no straining", "he hasn't eaten any lilies").
# A bare "no" counts only when it runs straight into the phrase ("no straining"), not "No, he hasn't peed",
# which is an answer followed by a real red flag. Missing a negation only over-triages; a wrong one could
# miss an emergency, so keep this list conservative.
_NEGATION = re.compile(
    r"\b(not|isn'?t|wasn'?t|no longer|never|didn'?t|doesn'?t|don'?t think|don'?t|hasn'?t|haven'?t"
    r"|won'?t|no(?=\s+(?!(?:he|she|it|they|i|we|my|our)\b)))\s+(\w+\s+){0,2}$",
    re.I,
)
# ...unless the negated word is "stop": "she hasn't stopped seizing" is still an emergency.
_STILL_GOING = re.compile(r"\b(stop\w*|quit|let up|eased)\b", re.I)


# Past history in the same clause ("he had a seizure two years ago", "last time she got hit by a car") isn't an
# emergency now. Only the clause holding the phrase counts, so "hit by a car last year and now he can't stand"
# still fires on "can't stand". Keep this list narrow: recent words ("yesterday", "this morning") are not history.
_HISTORY = re.compile(
    r"\b(\w+ (years?|months?) ago|last (time|year)|a (few|couple of) (years|months) (ago|back)|used to|in the past"
    r"|history of|years back|when (he|she|they) (was|were) (a kitten|little|young))\b",
    re.I,
)
_CLAUSE_END = re.compile(r"[.;!?,]|\b(and|but|so|then|now)\b", re.I)


def _clause(utterance: str, start: int, end: int) -> str:
    """The words around a match up to the nearest clause break on each side."""
    before = [m.end() for m in _CLAUSE_END.finditer(utterance, 0, start)]
    after = _CLAUSE_END.search(utterance, end)
    return utterance[(before[-1] if before else 0) : (after.start() if after else len(utterance))]


@dataclass(frozen=True)
class RedFlagHit:
    flag_id: str
    matched_text: str


class RedFlagDetector:
    def __init__(self, flags: list[RedFlag]):
        self._compiled = [
            (f.id, [re.compile(p, re.IGNORECASE) for p in f.patterns]) for f in flags
        ]

    def check(self, utterance: str) -> RedFlagHit | None:
        for flag_id, patterns in self._compiled:
            for pat in patterns:
                for m in pat.finditer(utterance):
                    prefix = utterance[max(0, m.start() - 30) : m.start()]
                    neg = _NEGATION.search(prefix)
                    if neg and not _STILL_GOING.search(neg.group(0)):
                        continue
                    if _HISTORY.search(_clause(utterance, m.start(), m.end())):
                        continue
                    return RedFlagHit(flag_id, m.group(0))
        return None
