"""Consistency check: replay scripted calls through the real model several times and compare the decisions.

Claude can't be made deterministic (no temperature or seed on the configured model), so this
measures how consistent it actually is. Each scenario in config/scenarios.yaml is a scripted call:
a caller ID, a fixed clinic time, and what the caller says turn by turn. Every run records a
decision signature, and the report shows, per scenario and per decision, how often the runs agreed:

  flow       the flow end_call reported
  urgency    the final urgency (emergency / same_day / routine)
  outcome    transferred / ended / still talking when the script ran out
  tools      the tools called, in order (a refused call is marked "!")
  requests   what was recorded for staff: type and urgency
  red_flags  red flags matched in code

Wording is not compared (it is expected to vary); the transcripts are in the JSON report.
Runs always use the mock PIMS and a temporary log folder: nothing is written to NectarVet.
"""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Callable
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, Field, field_validator

from .callerid import caller_id_from_number
from .config import Settings
from .pims.mock import MockPims
from .script import Script, load_script
from .session import CallSession

log = logging.getLogger(__name__)

FIELDS = ("flow", "urgency", "outcome", "tools", "requests", "red_flags")
LIST_FIELDS = ("tools", "requests", "red_flags")


class Scenario(BaseModel):
    id: str
    description: str = ""
    caller: str = ""  # caller ID; "" for withheld, a short number for a desk extension
    at: str  # clinic-local time, e.g. "2026-12-17T10:00" (Thursday morning, open)
    turns: list[str]  # what the caller says; "/keys 4105550142#" presses keys, "/callerid N" is a PBX update
    transfer_ok: bool = True
    expect: dict[str, str | list[str]] = Field(default_factory=dict)  # optional expected values per field
    # Looser checks, for decisions that must or must never happen whatever else the run does:
    #   includes: {tools: [take_message]}            every listed item appears (list fields only)
    #   excludes: {tools: [find_slots], outcome: [transferred]}   none of the listed values appear / is the value
    includes: dict[str, list[str]] = Field(default_factory=dict)
    excludes: dict[str, list[str]] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)  # for --tag selection, e.g. emergency, lunch, booking

    @field_validator("includes", "excludes")
    @classmethod
    def _known_fields(cls, v: dict) -> dict:
        unknown = set(v) - set(FIELDS)
        if unknown:
            raise ValueError(f"unknown fields: {sorted(unknown)}")
        return v

    @field_validator("includes")
    @classmethod
    def _list_fields_only(cls, v: dict) -> dict:
        scalar = set(v) - set(LIST_FIELDS)
        if scalar:
            raise ValueError(f"includes works on list fields only ({', '.join(LIST_FIELDS)}), not {sorted(scalar)}")
        return v

    def check_run(self, signature: dict) -> list[str]:
        """The includes/excludes rules this run broke, as short readable lines."""
        broken = []
        for f, items in self.includes.items():
            missing = [i for i in items if i not in signature[f]]
            if missing:
                broken.append(f"{f} lacks {', '.join(missing)}")
        for f, items in self.excludes.items():
            value = signature[f]
            found = [i for i in items if (i in value if isinstance(value, list) else i == value)]
            if found:
                broken.append(f"{f} has {', '.join(found)}")
        return broken


def load_scenarios(path: Path) -> list[Scenario]:
    raw = yaml.safe_load(Path(path).read_text()) or {}
    return [Scenario.model_validate(s) for s in raw.get("scenarios", [])]


# ---- fakes for the phone side ------------------------------------------------


class _ScriptedSTT:
    def __init__(self):
        self.on_utterance = None
        self.on_speech_started = None

    async def start(self) -> None: ...

    def feed(self, pcm: bytes) -> None: ...

    async def close(self) -> None: ...


class _TextTTS:
    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        return
        yield b""

    async def aclose(self) -> None: ...


class _NullSink:
    def write(self, pcm: bytes) -> None: ...

    def clear(self) -> None: ...

    def pending_ms(self) -> float:
        return 0.0


class _Control:
    def __init__(self, ok: bool):
        self.ok = ok

    async def transfer(self, target: str, **_handoff) -> bool:  # display, announce, number: unused here
        return self.ok

    async def hangup(self) -> None: ...


# ---- one run -------------------------------------------------------------------


@dataclass
class RunResult:
    signature: dict
    transcript: list[tuple[str, str]]
    usage: list[dict] = field(default_factory=list)
    error: str = ""


async def run_once(
    scenario: Scenario,
    settings: Settings,
    script_loader: Callable[[], Script],
    llm_factory: Callable[[], object],
    turn_timeout_s: float = 90.0,
) -> RunResult:
    script = script_loader()
    tz = ZoneInfo(script.clinic.timezone)
    script.set_clock(datetime.fromisoformat(scenario.at).replace(tzinfo=tz))
    pims = MockPims(settings.resolve(settings.pims.mock_data))  # always the mock: never touch the real PIMS
    calls: list[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        run_settings = settings.model_copy(update={"call_log_dir": tmp})
        stt = _ScriptedSTT()
        min_digits = settings.sip.min_external_digits if settings.sip else 10
        session = CallSession(
            settings=run_settings, script=script, pims=pims, llm_client=llm_factory(), stt=stt, tts=_TextTTS(),
            sink=_NullSink(), control=_Control(scenario.transfer_ok),
            caller_id=caller_id_from_number(scenario.caller, min_digits), transfer_target="sip:frontdesk",
        )
        session.playback_settle_s = 0
        executor = session.engine.executor
        original_run = executor.run

        async def recording_run(name, args):
            text, is_error = await original_run(name, args)
            calls.append(name + ("!" if is_error else ""))
            return text, is_error

        executor.run = recording_run
        error = ""
        try:
            await session.start()
            for turn in scenario.turns:
                await asyncio.wait_for(session.wait_idle(), turn_timeout_s)
                if session._finished.is_set():
                    break
                if turn.startswith("/keys"):
                    for key in turn[5:].strip():
                        session.feed_dtmf(key)
                    if not turn.rstrip().endswith("#"):
                        session._flush_digits()
                elif turn.startswith("/callerid"):
                    number = turn.split(maxsplit=1)[1] if " " in turn else ""
                    await session.caller_identified(caller_id_from_number(number, min_digits, "p-asserted-identity"))
                else:
                    await stt.on_utterance(turn)
                    if session._dictating:
                        # A scripted line is a whole utterance, after which the caller waits for an answer. A real
                        # caller's pause would end the voice message (end_silence_s); the runner doesn't wait that
                        # long, so it ends it here. Without this, every later line went into one voice message.
                        session._end_voice_message("caller paused")
            await asyncio.wait_for(session.wait_idle(), turn_timeout_s)
        except Exception as exc:  # a run that breaks is reported, not fatal
            log.exception("scenario %s failed", scenario.id)
            error = f"{type(exc).__name__}: {exc}"
        still_open = not session._finished.is_set()
        if still_open:
            await session.caller_hung_up()

    s = session.state
    end = s.end or {}
    if session.outcome.startswith("transferred"):
        outcome = "transferred"
    elif s.end:
        outcome = "ended"
    elif still_open:
        outcome = "still talking"
    else:
        outcome = session.outcome or "ended"
    signature = {
        "flow": end.get("flow", ""),
        "urgency": end.get("urgency", s.urgency),
        "outcome": outcome,
        "tools": calls,
        "requests": sorted(f"{r.get('type')}:{r.get('urgency', '')}" for r in s.requests),
        "red_flags": sorted(set(s.red_flags)),
    }
    return RunResult(signature, list(s.transcript), session.engine.usage, error)


# ---- many runs and the report -----------------------------------------------------


def _key(value) -> str:
    return json.dumps(value) if isinstance(value, list) else str(value)


def summarize(scenario: Scenario, results: list[RunResult]) -> dict:
    fields = {}
    for f in FIELDS:
        counts = Counter(_key(r.signature[f]) for r in results)
        top, n = counts.most_common(1)[0]
        entry = {"agreement": n / len(results), "values": dict(counts.most_common()), "most_common": top}
        if f in scenario.expect:
            want = _key(scenario.expect[f])
            entry["expected"] = want
            entry["expected_rate"] = counts.get(want, 0) / len(results)
        fields[f] = entry
    consistent = all(v["agreement"] == 1.0 for v in fields.values())
    broken = Counter(line for r in results for line in scenario.check_run(r.signature))
    as_expected = all(v.get("expected_rate", 1.0) == 1.0 for v in fields.values()) and not broken
    return {
        "id": scenario.id,
        "description": scenario.description,
        "runs": len(results),
        "consistent": consistent,
        "as_expected": as_expected,
        "errors": [r.error for r in results if r.error],
        "fields": fields,
        "rules_broken": {line: n for line, n in broken.most_common()},
    }


async def check(
    scenarios: list[Scenario],
    settings: Settings,
    runs: int,
    script_loader: Callable[[], Script] | None = None,
    llm_factory: Callable[[], object] | None = None,
    parallel: int = 3,
) -> tuple[list[dict], dict]:
    """Run every scenario `runs` times. Returns (per-scenario summaries, raw results for the report)."""
    if script_loader is None:
        path = settings.resolve(settings.script)
        script_loader = lambda: load_script(path)  # noqa: E731
    if llm_factory is None:
        import anthropic

        client = anthropic.AsyncAnthropic()
        llm_factory = lambda: client  # noqa: E731
    sem = asyncio.Semaphore(parallel)

    async def one(sc: Scenario) -> RunResult:
        async with sem:
            return await run_once(sc, settings, script_loader, llm_factory)

    summaries, raw = [], {}
    for sc in scenarios:
        results = list(await asyncio.gather(*(one(sc) for _ in range(runs))))
        summaries.append(summarize(sc, results))
        raw[sc.id] = [
            {"signature": r.signature, "transcript": r.transcript, "usage": r.usage, "error": r.error}
            for r in results
        ]
    return summaries, raw


def format_report(summaries: list[dict]) -> str:
    lines = []
    for s in summaries:
        status = "CONSISTENT" if s["consistent"] else "VARIES"
        if not s["as_expected"]:
            status += ", NOT AS EXPECTED"
        lines.append(f"\n{s['id']} ({s['runs']} runs): {status}")
        if s["description"]:
            lines.append(f"  {s['description']}")
        for f, v in s["fields"].items():
            mark = " " if v["agreement"] == 1.0 and v.get("expected_rate", 1.0) == 1.0 else "*"
            values = "; ".join(f"{val} x{n}" for val, n in v["values"].items())
            exp = f"  (expected {v['expected']}: {v['expected_rate']:.0%})" if "expected" in v else ""
            lines.append(f" {mark}{f:<10} {v['agreement']:>4.0%}  {values}{exp}")
        for line, n in s.get("rules_broken", {}).items():
            lines.append(f" *rule       {line} (in {n} of {s['runs']} runs)")
        for e in s["errors"]:
            lines.append(f"  error: {e}")
    total = len(summaries)
    ok = sum(1 for s in summaries if s["consistent"])
    expected = sum(1 for s in summaries if s["as_expected"])
    lines.append(f"\n{ok}/{total} scenarios gave the same decisions on every run; {expected}/{total} matched expectations.")
    return "\n".join(lines)


def usage_totals(raw: dict) -> dict:
    total = Counter()
    for runs in raw.values():
        for r in runs:
            for u in r["usage"]:
                for k in ("input", "output", "cache_read", "cache_write"):
                    total[k] += u.get(k, 0)
    return dict(total)
