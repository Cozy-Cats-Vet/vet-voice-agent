"""Second emergency check: Cloudflare's Clef-flash decision model, hosted on Workers AI.

Runs on every caller utterance next to the red-flag phrases (safety.py), while Claude works on its reply. It reads
the last few lines of the call and the clinic's own emergency list from script.yaml, and returns a probability.
One forward pass, no generated text, so the same input gives the same answer (up to GPU rounding).

Off unless clef.enabled is true in settings.yaml. If Cloudflare is slow or down the call goes on as before: the
phrase list and Claude still apply. Measured from the clinic (bench/clef, Dec 2026): 23 of 25 emergencies caught,
2 of 33 false alarms at a 0.5 cutoff and none at 0.7; about 200 ms median, 420 ms p95.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

import httpx

from .config import ClefSettings
from .script import Script

log = logging.getLogger(__name__)

RUN_URL = "{base}/accounts/{account}/ai/run/@cf/cloudflare/{model}"


def build_questions(script: Script) -> dict:
    """Typed questions from the clinic's triage lists, so editing script.yaml changes both checks."""
    t = script.triage
    return {
        "emergency": {
            "type": "noul",
            "instructions": (
                "Is the caller describing something happening to their cat now that matches any of these "
                "emergencies? Past history, negated symptoms ('no blood', 'not panting') and idioms don't count. "
                "Emergencies: " + "; ".join(t.emergency)
            ),
        },
        "urgency": {
            "type": "choice",
            "instructions": (
                "How urgent is what the caller describes about their cat right now? If it falls between two "
                "levels, pick the more urgent one. Requests with no symptoms are routine."
            ),
            "criteria": {
                "emergency": "; ".join(t.emergency),
                "same_day": "; ".join(t.same_day),
                "routine": "; ".join(t.routine) + "; no symptoms (appointments, refills, questions)",
            },
        },
    }


@dataclass(frozen=True)
class ClefVerdict:
    p_emergency: float
    urgency: str | None
    ms: float

    def is_emergency(self, threshold: float, use_urgency_choice: bool, disagree_threshold: float | None = None,
                     routine_threshold: float | None = None) -> bool:
        """p at or above the threshold, or Clef's own urgency choice is "emergency". When that urgency choice says
        same_day, p has to reach disagree_threshold instead: on a live run, "he's been throwing up since this
        morning" scored p=0.85 with urgency same_day, and the call was sent to the emergency line. When it says
        routine, p has to reach routine_threshold (falling back to disagree_threshold): "Are lilies poisonous to
        cats? I'm buying flowers for a friend" scored p=0.96 with urgency routine."""
        if use_urgency_choice and self.urgency == "emergency":
            return True
        need = threshold
        if self.urgency == "same_day" and disagree_threshold is not None:
            need = max(need, disagree_threshold)
        elif self.urgency == "routine":
            extra = routine_threshold if routine_threshold is not None else disagree_threshold
            if extra is not None:
                need = max(need, extra)
        return self.p_emergency >= need


class ClefChecker:
    def __init__(self, settings: ClefSettings, script: Script, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.questions = build_questions(script)
        self.url = RUN_URL.format(base=settings.api_base.rstrip("/"), account=settings.account_id, model=settings.model)
        self._client = client or httpx.AsyncClient(
            timeout=settings.timeout_s, headers={"Authorization": f"Bearer {settings.api_token}"}
        )

    @staticmethod
    def usable(settings: ClefSettings) -> bool:
        return bool(settings.enabled and settings.account_id and settings.api_token)

    async def check(self, transcript: list[tuple[str, str]]) -> ClefVerdict:
        """Score the last lines of the call. Raises on any HTTP or format problem; the caller treats that as no verdict."""
        lines = transcript[-self.settings.context_lines :]
        state = "\n".join(f"{'Caller' if who == 'caller' else 'Agent'}: {text}" for who, text in lines)
        body = {"model": self.settings.model, "state": state, "questions": self.questions}
        t0 = time.perf_counter()
        r = await self._client.post(self.url, json=body)
        r.raise_for_status()
        data = r.json()
        if "answers" not in data and isinstance(data.get("result"), dict):
            data = data["result"]  # Cloudflare's REST envelope
        answers = data["answers"]
        return ClefVerdict(_noul(answers["emergency"]), _choice(answers.get("urgency")), (time.perf_counter() - t0) * 1000)

    async def aclose(self) -> None:
        await self._client.aclose()


def _noul(ans) -> float:
    if isinstance(ans, (int, float)):
        return float(ans)
    if isinstance(ans, dict):
        for k in (ans.get("type"), "noul", "probability", "value"):
            if k and isinstance(ans.get(k), (int, float)):
                return float(ans[k])
    raise ValueError(f"unexpected noul answer: {ans!r}")


def _choice(ans) -> str | None:
    if ans is None:
        return None
    if isinstance(ans, str):
        return ans
    if isinstance(ans, dict):
        v = ans.get("choice")
        if isinstance(v, str):
            return v
        probs = v if isinstance(v, dict) else ans.get("probabilities")
        if isinstance(probs, dict) and probs:
            return max(probs, key=probs.get)
    raise ValueError(f"unexpected choice answer: {ans!r}")


# Lines that only close the call ("No, that's all. Thank you.") aren't sent to Clef: on a live run it flagged
# "No, that's all." at the end of a same-day call, and the caller got the emergency line instead of a goodbye.
# A line is skipped only if it has a closing phrase and nothing but filler besides: a bare "No" or "Yes" can answer
# a triage question ("Is he able to pee?" "No."), so those are always checked.
_CLOSING = re.compile(
    r"\b(?:that'?s (?:all|it|everything)|that is all|nothing else|nothing more|(?:i'?m|we'?re|i am|we are) "
    r"(?:good|all set)|all set|thank you|thanks?|appreciate it|bye(?: bye)?|goodbye|"
    r"have a (?:good|nice|great) (?:day|one|night|weekend)|you too|take care)\b"
)
_FILLER = re.compile(r"\b(?:no|nope|nah|okay|ok|alright|all right|great|perfect|so much|very much|again|for now|then)\b")


def is_closing_line(text: str) -> bool:
    """True if the line is only a goodbye, thanks or "that's all" (with at most filler like "no" or "okay")."""
    t = re.sub(r"[’`]", "'", text.lower())
    t = re.sub(r"[^a-z' ]+", " ", t)
    if len(t.split()) > 12 or not _CLOSING.search(t):
        return False
    rest = _FILLER.sub(" ", _CLOSING.sub(" ", t))
    return not rest.replace("'", " ").strip()
