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
                    return RedFlagHit(flag_id, m.group(0))
        return None
