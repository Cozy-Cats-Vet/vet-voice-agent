"""Staff calls in the portal: recorded calls answered by people, transcribed by Deepgram and summarized by
Claude (vetagent.calllog). They appear in the main Calls list beside the AI agent's calls, and each has its
own page with the summary, the transcript of every leg and the recordings.

Like the rest of the portal there is no sign-in here: these pages show whole conversations between staff
and clients, so the reverse proxy must keep them to clinic computers.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from ..calllog.filenames import ISO, parse_iso
from ..calllog.service import CallLogService
from .store import AUDIO_TYPES, CallRecord, _mmss

KEY_RE = re.compile(r"^(job-\d+|[A-Za-z0-9._-]{1,64})$")
OUTCOME_LABELS = {
    "appointment_booked": "Booked", "appointment_changed": "Appointment changed", "refill": "Refill",
    "medical_advice": "Advice", "results_given": "Results", "billing": "Billing", "message_taken": "Message taken",
    "transferred": "Transferred", "information_only": "Information", "no_conversation": "No conversation",
    "other": "",
}


def _last10(n: str | None) -> str:
    return "".join(c for c in (n or "") if c.isdigit())[-10:]


@dataclass
class StaffCall:
    """One staff call (all legs of it), shaped like CallRecord where the calls list needs it."""

    group_key: str
    legs: list[dict]
    data: dict | None  # the summary; None until Claude has written it
    tz: ZoneInfo
    agent_call: CallRecord | None = None  # the AI agent's call this was transferred from, if any
    source: str = "staff"
    name: str = field(init=False)

    def __post_init__(self):
        self.name = self.group_key

    @property
    def url(self) -> str:
        return f"/staff/{self.group_key}"

    @property
    def started(self) -> datetime:
        first = self.legs[0]
        return (parse_iso(first["call_started_at"] or first["first_seen_at"]) or datetime.now(timezone.utc)).astimezone(self.tz)

    @property
    def duration(self) -> str:
        secs = [leg["duration_seconds"] for leg in self.legs if leg["duration_seconds"] is not None]
        return _mmss(sum(secs)) if secs else ""

    @property
    def direction(self) -> str:
        return next((leg["call_direction"] for leg in self.legs if leg["remote_number"]), "") or ""

    @property
    def caller_number(self) -> str:
        return next((leg["remote_number"] for leg in self.legs if leg["remote_number"]), "") or ""

    @property
    def extensions(self) -> list[str]:
        return list(dict.fromkeys(leg["extension"] for leg in self.legs if leg["extension"]))

    @property
    def client_name(self) -> str:
        return (self.data or {}).get("client_name", "")

    @property
    def pets_discussed(self) -> list[str]:
        return list((self.data or {}).get("pets") or [])

    @property
    def urgency(self) -> str:
        return (self.data or {}).get("urgency") or "routine"

    @property
    def red_flags(self) -> list[str]:
        return list((self.data or {}).get("red_flags") or [])

    @property
    def outcome_kind(self) -> str:
        return "staff"

    @property
    def status(self) -> str:
        states = {leg["state"] for leg in self.legs}
        if states & {"detected", "stable", "transcribing"}:
            return "pending"
        if states <= {"failed", "skipped"}:
            return "failed"
        if self.data:
            return "done"
        # Waiting for Claude, or none coming: imported from the old call-log, or Claude gave up on it
        return "summarizing" if any(leg.get("needs_summary") for leg in self.legs) else "no_summary"

    @property
    def summary(self) -> str:
        if self.data:
            return self.data.get("summary", "")
        return {"pending": "(transcribing)", "failed": "(could not transcribe)",
                "no_summary": "(no summary)"}.get(self.status, "(summary coming)")

    @property
    def chips(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = [("Outgoing call by staff" if self.direction == "outbound" else "Answered by staff",
                                       "muted")]
        if self.agent_call is not None:
            out.append(("Transferred from AI agent", "good"))
        if self.red_flags:
            out.append(("Emergency words", "danger"))
        d = self.data or {}
        label = OUTCOME_LABELS.get(d.get("outcome", ""), "")
        if label:
            out.append((label, "normal"))
        if d.get("follow_up_needed"):
            out.append(("Follow-up needed", "warn"))
        if len(self.legs) > 1:
            out.append((f"{len(self.legs)} legs", "muted"))
        return out

    def inbox_items(self, *_):
        return []

    def leg_transcript(self, leg: dict) -> list[dict]:
        utts = json.loads(leg["utterances_json"]) if leg.get("utterances_json") else []
        if utts:
            return [{"at": _mmss(u["start"]), "speaker": u["speaker"], "text": u["text"]} for u in utts]
        text = leg.get("transcript_text") or ""
        return [{"at": "", "speaker": "", "text": line} for line in text.splitlines() if line.strip()]


def _day_bounds(day_from: date | None, day_to: date | None, tz: ZoneInfo) -> tuple[str | None, str | None]:
    since = datetime.combine(day_from, time(), tz).astimezone(timezone.utc).strftime(ISO) if day_from else None
    until = (datetime.combine(day_to + timedelta(days=1), time(), tz).astimezone(timezone.utc).strftime(ISO)
             if day_to else None)
    return since, until


def staff_calls(service: CallLogService, tz: ZoneInfo, agent_calls: list[CallRecord], *, q: str = "",
                urgency: str = "", day_from: date | None = None, day_to: date | None = None) -> list[StaffCall]:
    since, until = _day_bounds(day_from, day_to, tz)
    transferred: dict[str, list[CallRecord]] = {}
    for c in agent_calls:
        if c.outcome_kind == "transferred" and _last10(c.caller_number):
            transferred.setdefault(_last10(c.caller_number), []).append(c)
    out = []
    for g in service.store.list_calls(since=since, until=until, q=q):
        call = StaffCall(g["group_key"], g["legs"], g["summary"], tz)
        if urgency and call.urgency != urgency:
            continue
        num = _last10(call.caller_number)
        if num and call.direction == "inbound":
            for a in transferred.get(num, []):  # the agent's call started at most 15 minutes before this leg
                gap = (call.started - a.started).total_seconds()
                if -120 <= gap <= 900:
                    call.agent_call = a
                    break
        out.append(call)
    return out


def routes(service: CallLogService, tz: ZoneInfo, render, same_origin, agent_store) -> list[Route]:
    def load(key: str) -> StaffCall | None:
        if not KEY_RE.match(key):
            return None
        legs = service.store.members(key)
        if not legs:
            return None
        s = service.store.summary(key)
        return StaffCall(key, legs, s["data"] if s else None, tz)

    async def detail(request: Request) -> Response:
        call = load(request.path_params["key"])
        if call is None:
            return PlainTextResponse("Call not found", status_code=404)
        matches = [c for c in staff_calls(service, tz, agent_store.all(), day_from=call.started.date() - timedelta(days=1),
                                          day_to=call.started.date()) if c.group_key == call.group_key]
        if matches:
            call.agent_call = matches[0].agent_call
        s = service.store.summary(call.group_key)
        return render(request, "staff_detail.html", call=call, summary_error=(s or {}).get("last_error"),
                      legs=[{"leg": leg, "lines": call.leg_transcript(leg)} for leg in call.legs])

    async def audio(request: Request) -> Response:
        job = service.store.job(request.path_params["job_id"])
        if job is None:
            return PlainTextResponse("No recording", status_code=404)
        p = Path(job["source_path"])
        root = Path(service.cfg.recordings_dir).resolve()
        try:
            inside = p.resolve().is_relative_to(root)
        except OSError:
            inside = False
        if not inside or not p.is_file():
            return PlainTextResponse("The recording is not on the NAS any more", status_code=404)
        return FileResponse(p, media_type=AUDIO_TYPES.get(p.suffix.lower(), "application/octet-stream"))

    async def pending(request: Request) -> Response:
        counts, jobs = service.store.pending(limit=200)
        return render(request, "staff_pending.html", counts=counts, jobs=jobs, status=service.status(),
                      local=lambda v: parse_iso(v).astimezone(tz).strftime("%b %-d, %-I:%M %p") if parse_iso(v) else "")

    async def requeue(request: Request) -> Response:
        if not same_origin(request):
            return PlainTextResponse("Cross-site request refused", status_code=403)
        service.store.requeue(request.path_params["job_id"])
        return RedirectResponse("/staff/pending", status_code=303)

    return [
        Route("/staff/pending", pending),
        Route("/staff/jobs/{job_id:int}/requeue", requeue, methods=["POST"]),
        Route("/staff/jobs/{job_id:int}/audio", audio),
        Route("/staff/{key}", detail),
    ]
