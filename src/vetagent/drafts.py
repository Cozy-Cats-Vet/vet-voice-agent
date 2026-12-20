"""Turn calls staff marked as wrong into scenario drafts for config/scenarios.yaml, with personal details removed.

Staff mark a call on its portal page ("This call was handled wrong"), with the urgency it should have had and a
note. `python -m vetagent draft-scenarios` writes a YAML file of drafts, one per marked call, under
logs/scenario-drafts/ (never into the repository). Each draft has the caller's lines in order, the clinic time
moved to the scenario week (same weekday and time, Dec 14-20 2026), the mock client in place of the real one, and
`expect.urgency` from the correction. A person reads each draft, fixes the wording and expectations, and copies
it into config/scenarios.yaml.

Redaction, before anything is written: digit runs of 7 or more (spoken or written: phone, card and account
numbers) are replaced, emails and card expiry dates removed, and the client's and pets' names from the record
swapped for the mock client's. Other names (staff, family, a pet the records don't know) can't be found reliably,
so the file starts with a warning to read every line. Old call recordings had card numbers read out: that is why
this never copies a transcript as is.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

CORRECTION_URGENCIES = ("emergency", "same_day", "routine")

_WORD_DIGITS = r"zero|oh|one|two|three|four|five|six|seven|eight|nine"
_DIGIT_RUN = re.compile(rf"\b(?:\d|{_WORD_DIGITS})\b(?:[\s,.()/-]*\b(?:\d|{_WORD_DIGITS})\b)*|\d[\d\s().-]*\d", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(\.[\w-]+)+\b")
_EXPIRY = re.compile(r"\b(0?[1-9]|1[0-2])\s*/\s*(\d{2}|\d{4})\b")

MOCK_CLIENT = {"first": "Dana", "last": "Morales", "number": "4105550142", "pets": ["Biscuit", "Miso"]}
UNKNOWN_CALLER = "4105551234"
SCENARIO_MONDAY = datetime(2026, 12, 14)


def _digits(text: str) -> int:
    return len(re.findall(rf"\d|\b(?:{_WORD_DIGITS})\b", text, re.I))


def redact(text: str, names: dict[str, str]) -> str:
    """Personal details out of one caller line. `names` maps real names (client, pets) to mock ones."""
    text = _EMAIL.sub("[email removed]", text)
    text = _EXPIRY.sub("[date removed]", text)

    def number(m: re.Match) -> str:
        n = _digits(m.group(0))
        if n >= 13:
            return "[card number removed]"
        if n >= 7:
            return "410-555-0142"
        return m.group(0)

    text = _DIGIT_RUN.sub(number, text)
    for real, mock in sorted(names.items(), key=lambda kv: -len(kv[0])):
        if len(real) >= 2:
            text = re.sub(rf"\b{re.escape(real)}\b", mock, text, flags=re.I)
    return text


def _names(record: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    client = record.get("client") or {}
    parts = (client.get("name") or "").split()
    if parts:
        out[parts[0]] = MOCK_CLIENT["first"]
        if len(parts) > 1:
            out[parts[-1]] = MOCK_CLIENT["last"]
    for i, pet in enumerate(record.get("pets") or []):
        if pet.get("name"):
            out[pet["name"]] = MOCK_CLIENT["pets"][i % len(MOCK_CLIENT["pets"])]
    return out


def scenario_time(started_at: str, tz: ZoneInfo) -> str:
    """The same weekday and clinic time in the scenario week (Mon Dec 14 - Sun Dec 20, 2026)."""
    dt = datetime.fromisoformat(started_at)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(tz)
    day = SCENARIO_MONDAY + timedelta(days=local.weekday())
    return day.replace(hour=local.hour, minute=local.minute).strftime("%Y-%m-%dT%H:%M")


def draft(record: dict, tz: ZoneInfo, name: str) -> dict:
    """One scenario draft from a corrected call record."""
    corr = record.get("correction") or {}
    names = _names(record)
    turns = [redact(x.get("text", ""), names) for x in record.get("transcript_lines") or []
             if x.get("speaker") == "caller" and x.get("text", "").strip()]
    if not turns:  # older records: plain "speaker: text" lines
        turns = [redact(line.partition(": ")[2], names) for line in (record.get("transcript") or "").splitlines()
                 if line.startswith("caller: ")]
    out = {
        # The record's file name holds the caller's number: only its date and a short hash go into the id.
        "id": "draft_" + name[:8] + "_" + hashlib.sha256(name.encode()).hexdigest()[:6],
        "tags": ["from_real_call"],
        "description": "DRAFT from a call staff marked as wrong: " + redact(corr.get("note", "").strip(), names)[:300],
        "caller": MOCK_CLIENT["number"] if record.get("client") else UNKNOWN_CALLER,
        "at": scenario_time(record.get("started_at") or datetime.now(timezone.utc).isoformat(), tz),
        "turns": turns,
    }
    if corr.get("urgency") in CORRECTION_URGENCIES:
        out["expect"] = {"urgency": corr["urgency"]}
    return out


def corrected(folder: Path, days: float | None = None) -> list[tuple[str, dict]]:
    now = datetime.now().timestamp()
    out = []
    for p in sorted(Path(folder).glob("*.json")):
        if days is not None and now - p.stat().st_mtime > days * 86400:
            continue
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if rec.get("correction"):
            out.append((p.stem, rec))
    return out


HEADER = """# Scenario drafts from calls staff marked as wrong. NOT ready to use as is.
# Personal details were replaced automatically (numbers, emails, card dates, the client's and pets' names from the
# record), but other names and details can't be caught reliably. Before copying a draft into config/scenarios.yaml:
#   1. Read every line and remove anything that could identify a person or a payment.
#   2. Reword turns so each answers the question the agent should ask next (the scripted caller doesn't listen).
#   3. Check `expect`, and add `excludes` for what must never happen. Give it a real id and tags.
# Never commit this file.
"""


def write_drafts(folder: Path, out_dir: Path, tz: ZoneInfo, days: float | None = None) -> tuple[Path | None, int]:
    items = corrected(folder, days)
    if not items:
        return None, 0
    drafts = [draft(rec, tz, name) for name, rec in items]
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"drafts-{datetime.now().strftime('%Y%m%dT%H%M%S')}.yaml"
    path.write_text(HEADER + yaml.safe_dump({"scenarios": drafts}, sort_keys=False, allow_unicode=True, width=120))
    return path, len(drafts)
