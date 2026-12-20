"""Review of the agent's own calls after they end: free checks in code, then an optional grade by Claude.

The checks read the call record the session writes (logs/calls/*.json) and look for decisions that break the
clinic's rules: an emergency that wasn't transferred while open or referred while closed, a transfer while
closed for anything but an emergency, a same-day problem left with nothing done, a message the agent said it
passed on but never recorded, the same refused tool call over and over, a call that ended early.

The grade sends the transcript and the agent's actions (never audio, never records data beyond what the call
record holds) to Claude with the script's rules, decision rules and triage lists, and asks for findings as JSON.
Both results go into the call record under "review"; the portal marks calls that need a look.

Runs in the portal process (`review.enabled` in settings.yaml) on records at least a minute old, or by hand:
    python -m vetagent review --days 7
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .script import Script

log = logging.getLogger("vetagent.review")

SEVERITIES = ["high", "medium", "low"]

SCHEMA = {
    "type": "object",
    "properties": {
        "needs_review": {"type": "boolean", "description": "True if staff should look at this call"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": SEVERITIES},
                    "rule": {"type": "string", "description": "The clinic rule or decision rule that was broken, briefly"},
                    "quote": {"type": "string", "description": "The agent's or caller's words that show it, verbatim"},
                    "explanation": {"type": "string", "description": "What went wrong and what should have happened, one or two sentences"},
                },
                "required": ["severity", "rule", "quote", "explanation"],
                "additionalProperties": False,
            },
        },
        "urgency_should_be": {"type": "string", "enum": ["emergency", "same_day", "routine"]},
    },
    "required": ["needs_review", "findings", "urgency_should_be"],
    "additionalProperties": False,
}

INSTRUCTIONS = """You review calls handled by a veterinary clinic's automated phone assistant, after the call has ended.
Check the assistant's decisions against the clinic's rules below. Report only real mistakes that matter to the clinic
or the caller: wrong urgency, a missed or invented emergency, a transfer or message that should or shouldn't have
happened, a diagnosis or medical advice, record details read out, a promise of an appointment time, a guess at prices
or policies, a question skipped that would have changed the urgency, being unkind or confusing. Don't report wording
choices, small talk or speech-recognition slips that didn't change anything. Quote the words that show each problem.
Severity: high = could harm a cat or leaves a caller without help; medium = wrong handling staff must fix; low = minor.
needs_review is true when there is any high or medium finding. urgency_should_be is the urgency the clinic's triage
lists give for what the caller said."""


# ---- free checks in code ---------------------------------------------------------------------------------------


def _finding(severity: str, rule: str, explanation: str, quote: str = "") -> dict:
    return {"severity": severity, "rule": rule, "quote": quote, "explanation": explanation, "source": "code"}


def code_findings(record: dict) -> list[dict]:
    """Decisions in the call record that break a clinic rule, found without any model."""
    out: list[dict] = []
    actions = record.get("actions") or []
    requests = record.get("requests") or []
    outcome = (record.get("outcome") or "").lower()
    urgency = record.get("urgency") or "routine"
    transferred = outcome.startswith("transferred")
    agent_lines = [x.get("text", "") for x in record.get("transcript_lines") or [] if x.get("speaker") == "agent"]

    emergency = [a for a in actions if a.get("kind") == "emergency_response"]
    if urgency == "emergency" and not emergency and not transferred:
        # The fixed emergency response always runs on a phrase or Clef flag; without it the model handled it alone.
        out.append(_finding("medium", "Emergencies are transferred while open or referred while closed",
                            "The call ended as an emergency without the fixed emergency response or a transfer. "
                            "Check the caller was sent to the emergency hospital or put through."))
    hung_up = outcome.startswith("caller hung up")
    for a in emergency:
        if (a.get("clinic_open") and a.get("action") == "transfer" and not hung_up
                and not any(x.get("kind") == "transfer" for x in actions)):
            out.append(_finding("high", "Emergencies are transferred while the clinic is open",
                                "An emergency response started while open, but no transfer was attempted."))

    tool_calls = [a for a in actions if a.get("kind") == "tool"]

    if urgency == "same_day" and not transferred and not any(r.get("type") == "message" for r in requests):
        out.append(_finding("medium", "Same-day problems are transferred while open, or left as an urgent message",
                            "The call was same-day, but it was neither transferred nor left as a message."))

    said_passed = [t for t in agent_lines if "passed your message" in t.lower() or "passed that request" in t.lower()]
    if said_passed and not requests:
        out.append(_finding("high", "Messages are recorded before the caller is told they were passed on",
                            "The agent told the caller their message or request was passed on, but nothing was "
                            "recorded.", said_passed[0][:200]))

    refused = Counter((a.get("tool"), json.dumps(a.get("args"), sort_keys=True, default=str))
                      for a in tool_calls if a.get("refused"))
    for (tool, _), n in refused.items():
        if n >= 3:
            out.append(_finding("medium", "Follow a tool's instruction when it refuses",
                                f"The same {tool} call was refused {n} times in a row."))

    if any(r.get("type") == "unfinished" for r in requests):
        out.append(_finding("low", "Calls end with a recorded outcome",
                            "The call ended before the agent finished; the caller's words were saved as is."))
    return out


# ---- grade by Claude ----------------------------------------------------------------------------------------------


def build_prompt(script: Script, record: dict) -> tuple[str, str]:
    t = script.triage
    rules = "\n".join(f"- {r}" for r in script.rules)
    decisions = "\n".join(f"{i}. {r}" for i, r in enumerate(script.decision_rules, 1))
    triage = (
        "Emergency: " + "; ".join(t.emergency) + "\nSame day: " + "; ".join(t.same_day)
        + "\nRoutine: " + "; ".join(t.routine)
    )
    system = (f"{INSTRUCTIONS}\n\nThe clinic is {script.clinic.name}.\n\n<rules>\n{rules}\n</rules>\n\n"
              f"<decision_rules>\n{decisions}\n</decision_rules>\n\n<triage>\n{triage}\n</triage>")
    lines = "\n".join(f"[{x.get('at_s', '')}s] {x.get('speaker', '')}: {x.get('text', '')}"
                      for x in record.get("transcript_lines") or [])
    if not lines:
        lines = record.get("transcript") or ""
    acts = []
    for a in record.get("actions") or []:
        if a.get("kind") == "tool":
            acts.append(f"[{a.get('at_s')}s] tool {a.get('tool')}({json.dumps(a.get('args'), default=str)}) -> "
                        f"{'REFUSED: ' if a.get('refused') else ''}{str(a.get('result', ''))[:300]}")
        else:
            detail = {k: v for k, v in a.items() if k not in ("at_s", "kind")}
            acts.append(f"[{a.get('at_s')}s] {a.get('kind')} {json.dumps(detail, default=str)}")
    user = (
        f"Call started {record.get('started_at', '')}, lasted {record.get('duration_s', '')} s.\n"
        f"Final urgency recorded: {record.get('urgency', '')}. Outcome: {record.get('outcome', '')}.\n"
        f"Requests recorded for staff: {json.dumps(record.get('requests') or [], default=str)[:2000]}\n\n"
        f"<actions>\n" + "\n".join(acts) + "\n</actions>\n\n<transcript>\n" + lines + "\n</transcript>"
    )
    return system, user


class ReviewError(Exception):
    pass


async def grade(client, model: str, effort: str, script: Script, record: dict) -> dict:
    system, user = build_prompt(script, record)
    try:
        response = await client.messages.create(
            model=model, max_tokens=3000, system=system, messages=[{"role": "user", "content": user}],
            output_config={"effort": effort, "format": {"type": "json_schema", "schema": SCHEMA}},
        )
    except Exception as exc:
        raise ReviewError(f"Claude request failed: {type(exc).__name__}: {exc}") from exc
    if response.stop_reason in ("refusal", "max_tokens"):
        raise ReviewError(f"no usable answer ({response.stop_reason})")
    text = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ReviewError("Claude's answer wasn't valid JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ReviewError("Claude's answer is missing fields")
    for f in data["findings"]:
        f["source"] = "claude"
    return data


# ---- one record, and the folder ----------------------------------------------------------------------------------


def needs_review(findings: list[dict]) -> bool:
    return any(f.get("severity") in ("high", "medium") for f in findings)


async def review_record(path: Path, script: Script, client=None, model: str = "", effort: str = "low") -> dict:
    """Review one call record and save the result in it under "review". Claude is used only when client is set."""
    record = json.loads(path.read_text())
    findings = code_findings(record)
    review: dict = {"reviewed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "model": ""}
    if client is not None:
        try:
            g = await grade(client, model, effort, script, record)
            findings += g["findings"]
            review["model"] = model
            review["urgency_should_be"] = g.get("urgency_should_be", "")
            if g.get("urgency_should_be") and g["urgency_should_be"] != (record.get("urgency") or "routine"):
                findings.append(_finding("medium", "Urgency follows the triage lists",
                                         f"Recorded as {record.get('urgency') or 'routine'}, but the triage lists "
                                         f"give {g['urgency_should_be']}."))
        except ReviewError as exc:
            log.warning("review of %s: %s", path.name, exc)
            review["error"] = str(exc)
    findings.sort(key=lambda f: SEVERITIES.index(f.get("severity", "low")))
    review["findings"] = findings
    review["needs_review"] = needs_review(findings)
    # Re-read just before writing so a concurrent write (alerts, staff marking) isn't lost.
    fresh = json.loads(path.read_text())
    fresh["review"] = review
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(fresh, indent=2))
    tmp.replace(path)
    return review


def pending(folder: Path, min_age_s: float = 60, days: float | None = None, force: bool = False) -> list[Path]:
    """Call records with no review yet (or all, with force), oldest first."""
    now = datetime.now().timestamp()
    out = []
    for p in sorted(Path(folder).glob("*.json")):
        age = now - p.stat().st_mtime
        if age < min_age_s or (days is not None and age > days * 86400):
            continue
        if not force:
            try:
                if "review" in json.loads(p.read_text()):
                    continue
            except (OSError, ValueError):
                continue
        out.append(p)
    return out


class ReviewWorker:
    """Background task in the portal: reviews new call records every interval_s."""

    def __init__(self, folder: Path, load_script, client, model: str, effort: str, interval_s: float = 60):
        self.folder, self.load_script = Path(folder), load_script
        self.client, self.model, self.effort, self.interval_s = client, model, effort, interval_s
        self._task: asyncio.Task | None = None

    async def run_once(self) -> int:
        done = 0
        for p in pending(self.folder, days=2):
            try:
                await review_record(p, self.load_script(), self.client, self.model, self.effort)
                done += 1
            except Exception:
                log.exception("could not review %s", p.name)
        return done

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("review pass failed")
            await asyncio.sleep(self.interval_s)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="call-review")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
