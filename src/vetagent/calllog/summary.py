"""Summarize one staff call (all its legs) with Claude, as structured JSON.

The fields match what the portal already shows for the AI agent's calls (urgency, pets, a short summary),
so both kinds of call sit in one list. The instructions come from script.yaml (`staff_calls`), editable on
the portal's Script page. Red-flag words are found in code with the agent's own red-flag list, not by Claude.
Only transcript text is sent, never audio.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from ..safety import RedFlagDetector
from ..script import Script
from .filenames import parse_iso

log = logging.getLogger("vetagent.calllog.summary")

OUTCOMES = ["appointment_booked", "appointment_changed", "refill", "medical_advice", "results_given",
            "billing", "message_taken", "transferred", "information_only", "no_conversation", "other"]

SCHEMA = {
    "type": "object",
    "properties": {
        "client_name": {"type": "string", "description": "Caller's or client's name as said in the call; empty if not said"},
        "pets": {"type": "array", "items": {"type": "string"}, "description": "Names of the cats discussed"},
        "reason": {"type": "string", "description": "Why they called, one short sentence"},
        "outcome": {"type": "string", "enum": OUTCOMES},
        "outcome_detail": {"type": "string", "description": "What was agreed or done, one short sentence"},
        "follow_up_needed": {"type": "boolean"},
        "follow_up": {"type": "string", "description": "Who must do what by when; empty if nothing is needed"},
        "urgency": {"type": "string", "enum": ["emergency", "same_day", "routine"]},
        "summary": {"type": "string", "description": "Two to four plain sentences for a colleague"},
    },
    "required": ["client_name", "pets", "reason", "outcome", "outcome_detail", "follow_up_needed", "follow_up",
                 "urgency", "summary"],
    "additionalProperties": False,
}


class SummaryError(Exception):
    pass


def describe_leg(leg: dict, tz: ZoneInfo, index: int) -> str:
    started = parse_iso(leg.get("call_started_at"))
    when = started.astimezone(tz).strftime("%a %b %-d %Y, %-I:%M %p") if started else "unknown time"
    direction = {"inbound": "incoming call from", "outbound": "outgoing call to",
                 "internal_transfer": "transferred inside the clinic"}.get(leg.get("call_direction") or "", "call")
    who = leg.get("remote_number") or ""
    ext = f", extension {leg['extension']}" if leg.get("extension") else ""
    return f"Leg {index} ({when}, {direction} {who}{ext}):".replace("  ", " ")


def build_prompt(script: Script, legs: list[dict], tz: ZoneInfo) -> tuple[str, str]:
    sc = script.staff_calls
    system = f"{sc.summary_instructions.strip()}\n\nThe clinic is {script.clinic.name}."
    if sc.also_note:
        system += "\nAlso note:\n" + "\n".join(f"- {n}" for n in sc.also_note)
    system += ("\n\nUrgency: emergency = the cat may need care right now; same_day = needs attention today; "
               "routine = anything else. If nobody spoke (voicemail beep, hang-up), use outcome no_conversation.")
    parts = []
    for i, leg in enumerate(legs, 1):
        text = (leg.get("transcript_text") or "").strip() or "(nothing transcribed)"
        parts.append(f"{describe_leg(leg, tz, i)}\n{text}")
    user = "Summarize this call. It may have several legs if it was transferred.\n\n" + "\n\n".join(parts)
    return system, user


def red_flags(script: Script, legs: list[dict]) -> list[str]:
    detector = RedFlagDetector(script.red_flags)
    hits: list[str] = []
    for leg in legs:
        for line in (leg.get("transcript_text") or "").splitlines():
            hit = detector.check(line.split(":", 1)[-1])
            if hit and hit.flag_id not in hits:
                hits.append(hit.flag_id)
    return hits


async def summarize(client, model: str, effort: str, script: Script, legs: list[dict], tz: ZoneInfo) -> dict:
    """Returns the summary dict (SCHEMA plus red_flags). Raises SummaryError."""
    system, user = build_prompt(script, legs, tz)
    try:
        response = await client.messages.create(
            model=model,
            max_tokens=4000,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": SCHEMA}},
        )
    except Exception as exc:  # anthropic.APIError and network errors: retried later by the worker
        raise SummaryError(f"Claude request failed: {type(exc).__name__}: {exc}") from exc
    if response.stop_reason == "refusal":
        raise SummaryError("Claude declined to summarize this call")
    if response.stop_reason == "max_tokens":
        raise SummaryError("the summary was cut off")
    text = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SummaryError("Claude's answer wasn't valid JSON") from exc
    if not isinstance(data, dict) or data.get("urgency") not in ("emergency", "same_day", "routine"):
        raise SummaryError("Claude's answer is missing fields")
    data["red_flags"] = red_flags(script, legs)
    data["summarized_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    return data
