"""Read the per-call JSON logs and describe them for the web page."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

NAME_RE = re.compile(r"^\d{8}T\d{6}_[A-Za-z0-9]+(?:_[0-9a-f]{6})?$")  # <start time>_<caller or 'unknown'>[_<tag>]
AUDIO_TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg"}
URGENCY_ORDER = {"emergency": 0, "same_day": 1, "routine": 2}
ITEM_RE = re.compile(r"^(\d{8}T\d{6}_[A-Za-z0-9]+(?:_[0-9a-f]{6})?)-(\d{1,3})$")  # inbox item id: <call name>-<request index>
KIND_LABELS = {"message": "Message", "appointment": "Appointment request", "booking": "Time requested",
               "unfinished": "Call ended early"}
TOOL_TITLES = {
    "lookup_client": "Looked up client records",
    "request_appointment": "Appointment request for staff",
    "take_message": "Message for staff",
    "transfer_to_staff": "Transfer to staff requested",
    "end_call": "Agent ended the call",
    "find_slots": "Searched open times",
    "request_slot": "Requested a time (waiting for staff approval)",
    "record_voice_message": "Started listening for a voice message",
}


@dataclass
class Action:
    at: str  # "m:ss" from call start
    title: str
    details: list[str] = field(default_factory=list)
    tone: str = "normal"  # normal | good | warn | danger | muted


@dataclass
class CallRecord:
    name: str
    path: Path
    data: dict
    tz: ZoneInfo

    # ---- basics ---------------------------------------------------------------

    @property
    def url(self) -> str:
        return f"/calls/{self.name}"

    @property
    def source(self) -> str:
        return "agent"

    @property
    def started(self) -> datetime:
        return _dt(self.data.get("started_at"), self.tz)

    @property
    def duration(self) -> str:
        secs = self.data.get("duration_s")
        if secs is None:
            end = _dt(self.data.get("ended_at"), self.tz)
            secs = (end - self.started).total_seconds()
        return _mmss(secs)

    @property
    def caller_number(self) -> str:
        return self.data.get("caller_number") or ""

    @property
    def client_name(self) -> str:
        c = self.data.get("client")
        return c.get("name", "") if c else ""

    @property
    def pets_discussed(self) -> list[str]:
        ids = set(self.data.get("patient_ids") or [])
        pets = self.data.get("pets") or []
        named = [p["name"] for p in pets if p.get("id") in ids]
        for r in self.data.get("requests") or []:
            n = r.get("patient_name")
            if n and n not in named:
                named.append(n)
        return named

    @property
    def urgency(self) -> str:
        return self.data.get("urgency") or "routine"

    @property
    def flow(self) -> str:
        return self.data.get("reason") or ""

    @property
    def summary(self) -> str:
        return self.data.get("summary") or ""

    @property
    def outcome(self) -> str:
        return self.data.get("outcome") or ""

    @property
    def outcome_kind(self) -> str:
        o = self.outcome.lower()
        if o.startswith("transferred"):
            return "transferred"
        if "hung up" in o:
            return "hung up"
        if not o:
            return "unknown"
        return "completed"

    @property
    def red_flags(self) -> list[str]:
        return sorted(set(self.data.get("red_flags") or []))

    @property
    def chips(self) -> list[tuple[str, str]]:
        """Short labels for the list page: (label, tone)."""
        out: list[tuple[str, str]] = []
        if self.red_flags:
            out.append(("Emergency", "danger"))
        kinds = [r.get("type") for r in self.data.get("requests") or []]
        for kind, label in (("booking", "Time requested"), ("appointment", "Appointment request"), ("message", "Message"),
                            ("unfinished", "Call ended early")):
            n = kinds.count(kind)
            if n:
                out.append((label + (f" ×{n}" if n > 1 else ""), "normal"))
        if self.outcome_kind == "transferred":
            out.append(("Transferred", "good"))
        elif any(a.get("kind") == "transfer" and not a.get("ok") for a in self.data.get("actions") or []):
            out.append(("Transfer failed", "warn"))
        if self.outcome_kind == "hung up":
            out.append(("Hung up", "muted"))
        if self.needs_review:
            out.append(("Needs review", "warn"))
        return out

    @property
    def review(self) -> dict | None:
        """The after-call review (review.py), if the call has been reviewed."""
        r = self.data.get("review")
        return r if isinstance(r, dict) else None

    @property
    def needs_review(self) -> bool:
        return bool(self.review and self.review.get("needs_review"))

    # ---- detail page ----------------------------------------------------------------

    def transcript(self) -> list[dict]:
        lines = self.data.get("transcript_lines")
        if lines:
            return [{"at": _mmss(x.get("at_s")), "speaker": x.get("speaker", ""), "text": x.get("text", "")} for x in lines]
        out = []  # older logs: plain "speaker: text" lines
        for line in (self.data.get("transcript") or "").splitlines():
            who, _, text = line.partition(": ")
            out.append({"at": "", "speaker": who, "text": text})
        return out

    def actions(self) -> list[Action]:
        return describe_actions(self.data)

    def caller_id(self) -> list[dict]:
        return self.data.get("caller_id") or []

    def audio_file(self) -> Path | None:
        for ext in AUDIO_TYPES:
            p = self.path.with_suffix(ext)
            if p.exists():
                return p
        return None

    def recording_link(self, template: str) -> str:
        if not template:
            return ""
        started = self.started
        values = {
            "call_ref": self.data.get("call_ref") or "",
            "caller_number": self.caller_number,
            "date": started.strftime("%Y-%m-%d"),
            "time": started.strftime("%H:%M:%S"),
            "started_iso": started.isoformat(),
        }
        return template.format_map({k: quote(v, safe="") for k, v in values.items()})

    def inbox_items(self, default_mailbox: str = "front_desk") -> list["InboxItem"]:
        out = []
        for i, r in enumerate(self.data.get("requests") or []):
            if r.get("type") in KIND_LABELS:
                out.append(InboxItem(f"{self.name}-{i}", self, i, r, default_mailbox))
        return out

    def message_audio(self, index: int) -> Path | None:
        reqs = self.data.get("requests") or []
        if not 0 <= index < len(reqs):
            return None
        name = reqs[index].get("audio") or ""
        if not re.fullmatch(re.escape(self.name) + r"_msg\d{1,3}\.wav", name):
            return None
        p = self.path.parent / name
        return p if p.is_file() else None

    def matches(self, q: str) -> bool:
        if not q:
            return True
        q = q.lower().strip()
        digits = re.sub(r"\D", "", q)
        if digits and len(digits) >= 3 and digits in self.caller_number:
            return True
        hay = " ".join([self.client_name, self.summary, self.outcome, " ".join(self.pets_discussed)]).lower()
        return q in hay


@dataclass
class InboxItem:
    """Something staff need to act on: a message, an appointment or time request, or an unfinished call."""

    id: str
    call: CallRecord
    index: int
    r: dict
    default_mailbox: str
    read_at: str | None = None

    @property
    def kind(self) -> str:
        return self.r.get("type", "message")

    @property
    def label(self) -> str:
        if self.kind == "message" and self.r.get("verbatim") is not None:
            return "Voice message"
        return KIND_LABELS.get(self.kind, self.kind)

    @property
    def mailbox(self) -> str:
        return self.r.get("mailbox") or self.default_mailbox

    @property
    def urgency(self) -> str:
        return self.r.get("urgency") or self.call.urgency

    @property
    def title(self) -> str:
        r = self.r
        pet = r.get("patient_name")
        if self.kind == "appointment":
            return f"{(r.get('visit_type') or 'Visit').capitalize()}" + (f" for {pet}" if pet else "")
        if self.kind == "booking":
            when = ""
            if r.get("start"):
                when = datetime.fromisoformat(r["start"]).strftime("%a %b %-d, %-I:%M %p")
            return f"{r.get('visit_type') or 'Visit'} {when}".strip() + (f" for {pet}" if pet else "")
        return r.get("topic") or self.label

    @property
    def text(self) -> str:
        r = self.r
        if self.kind == "appointment":
            parts = [(r.get("notes") or "").rstrip(". "), r.get("preferred_times") and f"Preferred times: {r['preferred_times']}"]
            return ". ".join(p for p in parts if p)
        if self.kind == "booking":
            return r.get("chief_complaint") or r.get("notes") or ""
        return r.get("message") or ""

    @property
    def verbatim(self) -> str | None:
        return self.r.get("verbatim")

    @property
    def callback(self) -> str:
        return self.r.get("callback_number") or self.call.caller_number

    @property
    def callback_confirmed(self) -> bool:
        return bool(self.r.get("callback_confirmed"))

    @property
    def has_audio(self) -> bool:
        return self.call.message_audio(self.index) is not None

    @property
    def new_client(self) -> bool:
        return bool(self.r.get("new_client"))

    @property
    def saved_on_hangup(self) -> bool:
        return bool(self.r.get("saved_on_hangup"))

    @property
    def is_read(self) -> bool:
        return self.read_at is not None

    def matches(self, q: str) -> bool:
        if not q:
            return True
        hay = " ".join([self.title, self.text, self.verbatim or "", self.callback]).lower()
        return q.lower() in hay or self.call.matches(q)


class ReadState:
    """Which inbox items staff have marked read (SQLite, next to the call logs by default)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS read_state (item_id TEXT PRIMARY KEY, read_at TEXT NOT NULL)")

    def all(self) -> dict[str, str]:
        with closing(sqlite3.connect(self.path)) as con:
            return dict(con.execute("SELECT item_id, read_at FROM read_state"))

    def mark(self, ids: list[str], read: bool) -> None:
        ids = [i for i in ids if ITEM_RE.match(i)]
        with closing(sqlite3.connect(self.path)) as con, con:
            if read:
                now = datetime.now(timezone.utc).isoformat(timespec="seconds")
                con.executemany("INSERT OR IGNORE INTO read_state VALUES (?, ?)", [(i, now) for i in ids])
            else:
                con.executemany("DELETE FROM read_state WHERE item_id = ?", [(i,) for i in ids])


def describe_actions(data: dict) -> list[Action]:
    """Turn a call log's action list into readable steps. Older logs (no action list) fall back to requests."""
    actions = data.get("actions")
    if actions is None:
        return [_request_action(r, "") for r in data.get("requests") or []]
    out: list[Action] = []
    bookings = [r for r in data.get("requests") or [] if r.get("type") == "booking"]
    for a in actions:
        at = _mmss(a.get("at_s"))
        kind = a.get("kind")
        if kind == "tool":
            out.append(_tool_action(a, at, bookings))
        elif kind == "red_flag" and a.get("flag") == "clef":
            when = "after the assistant had started replying" if a.get("after_reply") else "before the assistant replied"
            out.append(Action(at, "Emergency check (Clef) flagged the caller's words",
                              [f"Probability of emergency {a.get('p_emergency')}, urgency {a.get('urgency') or 'n/a'}",
                               f"{when}, in {a.get('ms')} ms"], "danger"))
        elif kind == "clef_check" and "error" in a:
            out.append(Action(at, "Emergency check (Clef) unavailable", [str(a.get("error", ""))], "warn"))
        elif kind == "clef_check":
            if not a.get("flagged"):  # a flag shows as its own red_flag step
                out.append(Action(at, "Emergency check (Clef): not an emergency",
                                  [f"Probability of emergency {a.get('p_emergency')}, urgency "
                                   f"{a.get('urgency') or 'n/a'}, {a.get('ms')} ms"], "muted"))
        elif kind == "red_flag":
            out.append(Action(at, f"Emergency phrase detected: {a.get('flag', '')}",
                              [f"Caller said: \u201c{a.get('matched', '')}\u201d"], "danger"))
        elif kind == "emergency_response":
            what = ("transferring to staff" if a.get("action") == "transfer"
                    else "gave the after-hours emergency referral")
            out.append(Action(at, f"Emergency response: {what}",
                              ["Clinic was open" if a.get("clinic_open") else "Clinic was closed"], "danger"))
        elif kind == "transfer":
            ok = a.get("ok")
            out.append(Action(at, "Transferred to staff" if ok else "Transfer did not go through",
                              [x for x in (a.get("reason"), _urg(a.get("urgency"))) if x], "good" if ok else "warn"))
        elif kind == "voice_message_started":
            out.append(Action(at, "Caller started a voice message", [], "muted"))
        elif kind == "voice_message":
            details = [f"{a.get('words', 0)} words, {_mmss(a.get('seconds'))} long"]
            if a.get("ended_by"):
                details.append(f"Ended: {a['ended_by']}")
            out.append(Action(at, "Voice message ended", details, "muted"))
        elif kind == "keypad":
            out.append(Action(at, f"Caller keyed in {a.get('digits', '')}", [], "muted"))
        elif kind == "caller_id_change":
            out.append(Action(at, "Caller ID changed (call handed over)",
                              [f"{a.get('old') or 'unknown'} \u2192 {a.get('new')} (from {a.get('source')})"], "muted"))
    return out


def _tool_action(a: dict, at: str, bookings: list[dict]) -> Action:
    tool, args, result = a.get("tool", ""), a.get("args") or {}, a.get("result") or ""
    if a.get("refused"):
        return Action(at, f"Not done: {TOOL_TITLES.get(tool, tool)}", [result], "muted")
    if tool == "request_appointment":
        return _request_action({"type": "appointment", **args}, at)
    if tool == "take_message":
        return _request_action({"type": "message", **args}, at)
    if tool == "request_slot":
        b = bookings.pop(0) if bookings else {}
        return _request_action({"type": "booking", **b, **args}, at)
    if tool == "transfer_to_staff":
        return Action(at, TOOL_TITLES[tool], [x for x in (args.get("reason"), _urg(args.get("urgency"))) if x])
    if tool == "end_call":
        details = [x for x in (args.get("flow") and f"Reason: {args['flow'].replace('_', ' ')}", _urg(args.get("urgency"))) if x]
        return Action(at, TOOL_TITLES[tool], details, "muted")
    if tool == "lookup_client":
        query = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in args.items() if v)
        return Action(at, TOOL_TITLES[tool], [f"Searched: {query}", result.splitlines()[0] if result else ""], "muted")
    if tool == "find_slots":
        return Action(at, TOOL_TITLES[tool], [f"Visit type: {args.get('visit_type', '')}"], "muted")
    return Action(at, TOOL_TITLES.get(tool, tool), [result] if result else [], "muted")


def _request_action(r: dict, at: str) -> Action:
    kind = r.get("type")
    d: list[str] = []
    if kind == "booking":
        title = TOOL_TITLES["request_slot"]
        start = r.get("start")
        if start:
            d.append(f"Time: {datetime.fromisoformat(start).strftime('%A, %B %-d at %-I:%M %p')}")
        d += [f"Pet: {r['patient_name']}" if r.get("patient_name") else "", f"Visit: {r.get('visit_type', '')}",
              f"With: {r['provider']}" if r.get("provider") else "",
              f"Reason: {r['chief_complaint']}" if r.get("chief_complaint") else "",
              f"Other times that work: {r['alternative_times']}" if r.get("alternative_times") else ""]
    elif kind == "appointment":
        title = TOOL_TITLES["request_appointment"]
        d += [f"Pet: {r.get('patient_name', '')}" + (f" ({r['species']})" if r.get("species") else ""),
              f"Visit: {r.get('visit_type', '')}", _urg(r.get("urgency")),
              f"Preferred times: {r['preferred_times']}" if r.get("preferred_times") else "",
              f"Notes: {r['notes']}" if r.get("notes") else "",
              "New client: staff to call, register, and take payment" if r.get("new_client") else ""]
    else:
        title = TOOL_TITLES["take_message"]
        d += [f"Topic: {r.get('topic', '')}", f"Mailbox: {r['mailbox'].replace('_', ' ')}" if r.get("mailbox") else "",
              f"Message: {r.get('message', '')}", _urg(r.get("urgency"))]
    number = r.get("callback_number")
    if number:
        d.append(f"Callback: {_phone(number)}" + (" (confirmed with caller)" if r.get("callback_confirmed") else ""))
    return Action(at, title, [x for x in d if x], "warn" if r.get("urgency") in ("same_day", "emergency") else "normal")


def _urg(u: str | None) -> str:
    return {"emergency": "Urgency: emergency", "same_day": "Urgency: same day", "routine": "Urgency: routine"}.get(u or "", "")


def _phone(n: str) -> str:
    d = re.sub(r"\D", "", n)[-10:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else n


def _mmss(secs) -> str:
    if secs is None:
        return ""
    secs = int(round(float(secs)))
    return f"{secs // 60}:{secs % 60:02d}"


def _dt(value: str | None, tz: ZoneInfo) -> datetime:
    if not value:
        return datetime.fromtimestamp(0, timezone.utc).astimezone(tz)
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


class CallStore:
    """The call log folder. Files are parsed once and re-read only when they change."""

    def __init__(self, folder: Path, tz: ZoneInfo, default_mailbox: str = "front_desk"):
        self.folder = Path(folder)
        self.tz = tz
        self.default_mailbox = default_mailbox
        self._cache: dict[Path, tuple[float, CallRecord]] = {}

    def _load(self, path: Path) -> CallRecord | None:
        mtime = path.stat().st_mtime
        hit = self._cache.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        rec = CallRecord(path.stem, path, data, self.tz)
        self._cache[path] = (mtime, rec)
        return rec

    def all(self) -> list[CallRecord]:
        if not self.folder.is_dir():
            return []
        recs = [self._load(p) for p in self.folder.glob("*.json") if NAME_RE.match(p.stem)]
        return sorted((r for r in recs if r), key=lambda r: r.started, reverse=True)

    def get(self, name: str) -> CallRecord | None:
        if not NAME_RE.match(name):
            return None
        path = self.folder / f"{name}.json"
        return self._load(path) if path.is_file() else None

    def search(self, q: str = "", urgency: str = "", outcome: str = "",
               day_from: date | None = None, day_to: date | None = None) -> list[CallRecord]:
        out = []
        for r in self.all():
            d = r.started.date()
            if day_from and d < day_from or day_to and d > day_to:
                continue
            if urgency and r.urgency != urgency:
                continue
            if outcome == "review":
                if not r.needs_review:
                    continue
            elif outcome and r.outcome_kind != outcome:
                continue
            if r.matches(q):
                out.append(r)
        return out

    def inbox(self, read: dict[str, str], view: str = "unread", mailbox: str = "", urgency: str = "",
              kind: str = "", q: str = "") -> list[InboxItem]:
        """Inbox items, unread urgent ones first, then newest first."""
        out = []
        for rec in self.all():
            for item in rec.inbox_items(self.default_mailbox):
                item.read_at = read.get(item.id)
                if view == "unread" and item.is_read:
                    continue
                if mailbox and item.mailbox != mailbox or urgency and item.urgency != urgency:
                    continue
                if kind and item.kind != kind or not item.matches(q):
                    continue
                out.append(item)
        out.sort(key=lambda i: (i.is_read, URGENCY_ORDER.get(i.urgency, 3) if not i.is_read else 0,
                                -i.call.started.timestamp(), i.index))
        return out

    def unread_counts(self, read: dict[str, str]) -> tuple[int, int]:
        """(unread items, unread items that are urgent)."""
        items = [i for rec in self.all() for i in rec.inbox_items(self.default_mailbox) if i.id not in read]
        return len(items), sum(1 for i in items if i.urgency in ("emergency", "same_day"))
