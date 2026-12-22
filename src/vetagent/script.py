"""The clinic's call script: data model, loading, and system-prompt rendering.

The rendered system prompt depends only on script.yaml, so it is byte-identical
across calls and Claude's prompt cache serves it. Anything per-call (caller
record, current time) goes into the conversation instead.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator


# Everyday words for the same species, so "kitten" or "feline" counts as a cat.
_SPECIES_ALIASES = {
    "cat": {"cat", "kitten", "kitty", "kittie", "feline", "domestic shorthair", "domestic longhair"},
    "dog": {"dog", "puppy", "pup", "canine"},
}


def _species_key(species: str) -> str:
    s = species.strip().lower()
    for word in (s, s.removesuffix("s"), s.removesuffix("es")):
        for key, names in _SPECIES_ALIASES.items():
            if word in names:
                return key
    return s.removesuffix("s")


class EmergencyHospital(BaseModel):
    """Where callers go when the clinic can't help with an emergency. Spoken by code, never by the model."""

    name: str = ""
    address: str = ""  # include the town
    phone: str = ""
    hours: str = "open 24 hours"


_HOLIDAY_RE = re.compile(r"^(?:(\d{4})-)?(\d{2})-(\d{2})$")


class Holiday(BaseModel):
    """A day the clinic is closed all day. "MM-DD" repeats every year; "YYYY-MM-DD" is that day only."""

    date: str
    name: str = ""

    @field_validator("date", mode="before")
    @classmethod
    def _check_date(cls, v):
        if isinstance(v, date):  # YAML reads an unquoted 2026-11-26 as a date
            v = v.isoformat()
        v = str(v).strip()
        m = _HOLIDAY_RE.match(v)
        if not m:
            raise ValueError(f'"{v}" is not a date: use "12-25" (every year) or "2026-11-26" (that year only)')
        year, month, day = m.groups()
        try:
            date(int(year or 2024), int(month), int(day))  # 2024 is a leap year, so "02-29" is allowed
        except ValueError:
            raise ValueError(f'"{v}" is not a real date') from None
        return v

    def matches(self, day: date) -> bool:
        if len(self.date) == 10:
            return self.date == day.isoformat()
        return self.date == day.strftime("%m-%d")


class LunchBreak(BaseModel):
    """Staff don't answer the phone during lunch. Only emergencies are transferred; everything else is a message."""

    start: str = "12:00 PM"
    end: str = "1:00 PM"
    # Spoken when a caller asks for a person (or a same-day transfer is due) during lunch. {lunch_end} is filled in.
    say_when_transfer_requested: str = (
        "Our team is on their lunch break right now, but I can take a message, and they'll call you back after "
        "lunch, once we're back at {lunch_end}."
    )

    @field_validator("start", "end")
    @classmethod
    def _check_time(cls, v):
        if not _TIME_RE.fullmatch(v.strip()):
            raise ValueError(f'"{v}" is not a time like "12:00 PM"')
        return v.strip()

    @model_validator(mode="after")
    def _start_before_end(self):
        if self.start_time() >= self.end_time():
            raise ValueError("the lunch break must end after it starts")
        return self

    def start_time(self) -> time:
        return _to_time(*_TIME_RE.fullmatch(self.start).groups())

    def end_time(self) -> time:
        return _to_time(*_TIME_RE.fullmatch(self.end).groups())


class Clinic(BaseModel):
    name: str
    agent_name: str = Field(min_length=1)  # set only in script.yaml, so there is one place to change it
    agent_name_say: str = ""  # how the voice says agent_name, e.g. "Shivawn" for Siobhan; blank: as written
    phone: str = ""
    address: str = ""
    timezone: str = "America/New_York"
    hours: dict[str, str] = Field(default_factory=dict)
    holidays: list[Holiday] = Field(default_factory=list)  # closed all day, like after hours
    lunch_break: LunchBreak | None = None  # only emergencies are transferred during it
    emergency_referral: str = ""  # filled in from emergency_hospital or emergency_website when one is set
    emergency_hospital: EmergencyHospital | None = None
    # Instead of one hospital: a web page listing the emergency hospitals the clinic refers to. Callers are told to
    # go to an emergency hospital and given the address, spoken as emergency_website_say. Used when no
    # emergency_hospital is set.
    emergency_website: str = ""  # e.g. "https://cozycats.vet/emergencies"
    emergency_website_say: str = ""  # how it is spoken, e.g. "cozy cats dot vet slash emergencies"
    services: list[str] = Field(default_factory=list)
    species_seen: list[str] = Field(default_factory=list)
    policies: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _referral_from_hospital(self):
        h = self.emergency_hospital
        if self.emergency_referral:
            return self
        if h and h.name:
            self.emergency_referral = ", ".join(x for x in (h.name, h.address, h.hours, h.phone) if x)
        elif self.emergency_website:
            say = self.emergency_website_say or self.emergency_website
            self.emergency_referral = (
                f"go to an emergency animal hospital right away; the clinic's website lists the ones nearby at "
                f"{self.emergency_website} (say it as \"{say}\"). Never name a hospital or give a phone number for one."
            )
        return self


class NewClients(BaseModel):
    """What new clients are told when they ask for an appointment."""

    say: str = ""  # spoken after a new client's appointment request is recorded
    registration_fee: str = ""  # amount, e.g. "$40"; blank = the agent doesn't quote one
    appointment_prepayment: str = ""  # amount or rule; blank = the agent doesn't quote one
    guidance: list[str] = Field(default_factory=list)


class Greeting(BaseModel):
    known_caller: str
    unknown_caller: str
    # Filled into {person_option} while the clinic is open and not at lunch (when a person can take the call);
    # dropped otherwise, so callers aren't offered a team member nobody is there to be.
    person_option: str = ""


class Question(BaseModel):
    id: str
    ask: str
    guidance: str = ""


class Flow(BaseModel):
    id: str
    name: str
    when: str
    questions: list[Question] = Field(default_factory=list)
    completion: str = ""


class Triage(BaseModel):
    emergency: list[str] = Field(default_factory=list)
    same_day: list[str] = Field(default_factory=list)
    routine: list[str] = Field(default_factory=list)


class RedFlag(BaseModel):
    id: str
    patterns: list[str]


class EmergencyResponse(BaseModel):
    action_when_open: Literal["transfer", "advise"] = "transfer"
    action_when_closed: Literal["transfer", "advise"] = "advise"
    say_when_open: str
    say_when_closed: str
    # An emergency transfer that nobody picked up. Spoken by code, then the call continues.
    say_when_transfer_fails: str = (
        "I'm sorry, I couldn't reach our team. Please take your cat to {er_name} right away. "
        "They're at {er_address}, and their number is {er_phone}. Again, that's {er_phone}."
    )
    # The same during the lunch break. The clinic doesn't send callers to an emergency hospital at lunch, so the
    # caller leaves an urgent message instead (urgency emergency, flagged for an immediate callback).
    say_when_transfer_fails_lunch: str = (
        "I'm sorry, I couldn't reach our team right now. I'll take an urgent message, and they'll call you back "
        "as soon as possible."
    )


class Fallbacks(BaseModel):
    """Fixed lines for when the assistant itself can't continue (service down, or it declines a request).
    While open the caller is transferred; while closed (or if the transfer fails) they leave a voice message,
    recorded by code, and the call ends politely. Never silence."""

    trouble_open: str = "I'm sorry, I'm having trouble on my end. Let me connect you with our team."
    trouble_closed: str = (
        "I'm sorry, I'm having trouble on my end, and our office is closed. If your cat needs urgent care, "
        "please {er_call}. Otherwise, please leave a message, and our team will call you "
        "back after we open {next_open}."
    )
    cant_help_open: str = "I'm sorry, I'm not able to help with that myself. Let me connect you with our team."
    cant_help_closed: str = (
        "I'm sorry, I'm not able to help with that myself, and our office is closed. Please leave a message, "
        "and our team will call you back after we open {next_open}."
    )
    nobody_available: str = (
        "I'm sorry, no one is available right now. If your cat needs urgent care, please {er_call}. "
        "Otherwise, please leave a message, and our team will call you back as soon as they can."
    )
    # Lunch lines never send callers to an emergency hospital (the clinic's rule): they leave a message instead.
    trouble_lunch: str = (
        "I'm sorry, I'm having trouble on my end, and our team is on their lunch break. Please leave a message, "
        "and if it's urgent, say so, and our team will call you back as soon as they can."
    )
    nobody_available_lunch: str = (
        "I'm sorry, no one is available right now. Please leave a message, and if it's urgent, say so, and our "
        "team will call you back as soon as they can."
    )
    cant_help_lunch: str = (
        "I'm sorry, I'm not able to help with that myself, and our team is on their lunch break. Please leave a "
        "message, and they'll call you back after lunch, once we're back at {lunch_end}."
    )
    staff_gone_home: str = (
        "Our team has gone home for the day, but I can take a message, and they'll call you back after we open "
        "{next_open}."
    )
    message_saved: str = "Thank you. I've passed your message to our team. Goodbye."
    no_message: str = "I didn't hear a message. Please call us back after we open {next_open}. Goodbye."


class Phrase(BaseModel):
    """A fixed sentence for a key moment, so the agent says it the same way on every call."""

    when: str
    say: str


class Example(BaseModel):
    """A short example exchange showing the expected order and wording."""

    title: str
    exchange: str


class Transfer(BaseModel):
    say: str = "One moment while I connect you."


class Closing(BaseModel):
    say_hint: str = ""


class Keypad(BaseModel):
    """Phone-keypad (DTMF) entry for numbers."""

    enabled: bool = True
    digit_timeout_s: float = 3.0  # a pause this long ends the entry
    max_digits: int = 11  # 10-digit number, or 11 with a leading 1; '#' ends early, '*' starts over
    confirm: bool = True  # read the number back right away and ask the caller to confirm
    # Callback numbers for messages are read back the same way, however they were given (spoken, keyed or caller ID).
    confirm_callback: bool = True
    callback_caller_id_say: str = "Is {digits} the best number to reach you?"
    min_digits: int = 10  # shorter entries get too_short_say instead
    confirm_say: str = "I have {digits}. Is that right?"
    restart_say: str = "Okay, starting over. Go ahead and enter the number."
    too_short_say: str = "I only got {digits}. Please enter the full phone number, then press pound, or just say it."
    # Pressed on its own (not inside a number being keyed in): the caller wants a person. While the clinic is open
    # (not at lunch) the call is transferred straight away with operator_say; at lunch or when closed it is handled
    # like a spoken request for a person. "" turns it off.
    operator_key: str = "0"
    operator_say: str = "Okay, I'll connect you with a member of our team now. One moment."

    def readback(self, digits: str) -> tuple[str, bool]:
        """The confirmation line for a keyed entry, and whether the entry is long enough."""
        ok = len(digits) >= self.min_digits
        return (self.confirm_say if ok else self.too_short_say).format(digits=spell_digits(digits)), ok


class Mailbox(BaseModel):
    id: str
    name: str
    covers: str = ""  # what goes here, in plain words (the agent uses this to choose)


class CallLimits(BaseModel):
    """Silence and call length. Callers are asked once if they're still there before the call ends."""

    reprompt_after_s: float = 10.0  # no answer this long after the agent finishes speaking
    reprompt_say: str = "Are you still there?"
    goodbye_after_s: float = 8.0  # still nothing after the reprompt
    goodbye_say: str = (
        "I'm sorry, I can't hear you. Please call us back at {clinic_phone}. Goodbye."
    )
    wrap_up_after_min: float = 10.0  # the agent is told to wrap up (take a message or transfer)
    max_call_min: float = 15.0  # a fixed line, then the call ends; anything the caller said is kept in the inbox
    max_call_say: str = (
        "I'm sorry, I need to end our call now. I've passed what you told me to our team, and they'll follow up "
        "with you. Goodbye."
    )


class Messages(BaseModel):
    """Voicemail replacement: messages for staff, sorted into mailboxes, with the caller's own words and voice."""

    mailboxes: list[Mailbox] = Field(default_factory=lambda: [Mailbox(id="front_desk", name="Front desk")])
    default_mailbox: str = ""  # blank = the first mailbox; also used for appointment requests
    # Voicemail-style recording: the caller talks, the agent listens without interrupting.
    voice_messages: bool = True
    start_say: str = (
        "Go ahead, I'm listening. When you're finished, just say \"that's all\" or press pound."
    )
    end_phrases: list[str] = Field(
        # Only phrases nobody says mid-message ("I'm done with his pills" must not cut the caller off).
        default_factory=lambda: ["that's all", "that is all", "end of message"]
    )
    end_silence_s: float = 8.0  # a pause this long after the caller has said something ends the message
    no_speech_s: float = 10.0  # nothing at all said for this long ends it
    max_seconds: int = 180
    record_audio: bool = True  # keep the caller's voice for each voice message (played on the web page)
    # Caller hung up before any message, request or transfer: put what they said in the inbox anyway.
    unfinished_calls: bool = True
    unfinished_min_words: int = 4
    # What to tell callers about when they'll hear back. Only these are promised; never a specific time.
    callback_when_open: str = "as soon as they can during office hours"
    callback_when_closed: str = "after we open {next_open}"
    callback_at_lunch: str = "after lunch, once we're back at {lunch_end}"  # {lunch_end}: when the lunch break ends

    def mailbox_ids(self) -> list[str]:
        return [m.id for m in self.mailboxes]

    def default_id(self) -> str:
        return self.default_mailbox or (self.mailboxes[0].id if self.mailboxes else "front_desk")

    def mailbox_name(self, mailbox_id: str) -> str:
        return next((m.name for m in self.mailboxes if m.id == mailbox_id), mailbox_id.replace("_", " "))

    def strip_end_phrase(self, text: str) -> tuple[str, bool]:
        """Remove a closing phrase ("that's all") from the end of an utterance. Returns (text, found)."""
        t = text.strip()
        for phrase in sorted(self.end_phrases, key=len, reverse=True):
            words = [re.escape(w).replace("'", "['\u2019]?") for w in phrase.lower().replace("\u2019", "'").split()]
            m = re.search(r"(?:^|(?<=[^\w'\u2019]))" + r"\s+".join(words) + r"[\s.!?,]*$", t, re.IGNORECASE)
            if m:
                return re.sub(r"[\s,.;:-]+$", "", t[: m.start()]), True
        return t, False


_DIGIT_WORDS = "zero one two three four five six seven eight nine".split()


def spell_digits(digits: str) -> str:
    """'4105550142' -> 'four one zero, five five five, zero one four two' (words, so TTS reads each digit)."""
    d = "".join(c for c in digits if c.isdigit())
    words = lambda part: " ".join(_DIGIT_WORDS[int(c)] for c in part)  # noqa: E731
    if len(d) == 11 and d.startswith("1"):
        return "one, " + spell_digits(d[1:])
    if len(d) == 10:
        return ", ".join(words(p) for p in (d[:3], d[3:6], d[6:]))
    if len(d) == 7:
        return ", ".join(words(p) for p in (d[:3], d[3:]))
    return words(d)


class BookingType(BaseModel):
    key: str
    name: str
    when: str = ""
    pims_type_id: str = ""  # appointment type id in the PIMS (NectarVet)
    duration_minutes: int = 30
    species: list[str] = Field(default_factory=list)  # empty = any species


class Booking(BaseModel):
    """Self-service appointment requests. Every request waits for staff approval."""

    enabled: bool = False
    types: list[BookingType] = Field(default_factory=list)
    allowed_urgencies: list[Literal["routine", "same_day"]] = Field(default_factory=lambda: ["routine"])
    search_days: int = 10
    min_lead_minutes: int = 120
    max_slots_offered: int = 3
    never_book: list[str] = Field(default_factory=list)

    def type_by_key(self, key: str) -> BookingType | None:
        return next((t for t in self.types if t.key == key), None)


DEFAULT_STAFF_SUMMARY = (
    "You read transcripts of phone calls between a cat clinic's staff and callers, and write the note a "
    "colleague would want to read later. Say who called and about which cat, why, and what was agreed or done. "
    "Use only what the transcript says; never guess names, doses or dates. Speaker labels are automatic and "
    "may be wrong, so work out who is staff and who is the caller from what they say."
)


class StaffCalls(BaseModel):
    """How Claude summarizes recorded staff calls (portal: Calls, 'Answered by staff')."""

    summary_instructions: str = DEFAULT_STAFF_SUMMARY
    # Extra things to look for in every call, one per line, e.g. "Note any mention of a deposit."
    also_note: list[str] = Field(default_factory=list)


class Script(BaseModel):
    clinic: Clinic
    greeting: Greeting
    style: list[str] = Field(default_factory=list)
    rules: list[str] = Field(default_factory=list)
    flows: list[Flow]
    triage: Triage = Field(default_factory=Triage)
    red_flags: list[RedFlag] = Field(default_factory=list)
    emergency_response: EmergencyResponse
    transfer: Transfer = Field(default_factory=Transfer)
    fallbacks: Fallbacks = Field(default_factory=Fallbacks)
    closing: Closing = Field(default_factory=Closing)
    booking: Booking = Field(default_factory=Booking)
    keypad: Keypad = Field(default_factory=Keypad)
    new_clients: NewClients = Field(default_factory=NewClients)
    messages: Messages = Field(default_factory=Messages)
    call_limits: CallLimits = Field(default_factory=CallLimits)
    staff_calls: StaffCalls = Field(default_factory=StaffCalls)
    decision_rules: list[str] = Field(default_factory=list)
    phrases: list[Phrase] = Field(default_factory=list)
    examples: list[Example] = Field(default_factory=list)
    _fixed_now: datetime | None = PrivateAttr(default=None)

    # ---- helpers -----------------------------------------------------------

    def for_voice(self, text: str) -> str:
        """Text as sent to text-to-speech: the agent's name respelled the way it should sound. Transcripts, the
        portal and the desk phone's display keep the written name."""
        c = self.clinic
        if not (c.agent_name and c.agent_name_say):
            return text
        return re.sub(rf"\b{re.escape(c.agent_name)}\b", lambda _: c.agent_name_say, text, flags=re.IGNORECASE)

    def fill(self, template: str, **extra: str) -> str:
        c = self.clinic
        h = c.emergency_hospital or EmergencyHospital()
        website = c.emergency_website_say or c.emergency_website
        if h.name and h.phone:
            er_call = f"call {h.name} at {spell_digits(h.phone)}"
        elif website:
            er_call = f"go to an emergency animal hospital right away. Our website lists the ones near us, at {website}"
        else:
            er_call = "go to the nearest emergency animal hospital right away"
        values = {
            "clinic_name": self.clinic.name,
            "agent_name": self.clinic.agent_name,
            "clinic_phone": spell_digits(self.clinic.phone) if self.clinic.phone else "",
            "er_name": h.name or "the nearest emergency animal hospital",
            "er_address": h.address,
            "er_hours": h.hours,
            "er_phone": spell_digits(h.phone) if h.phone else "",
            "er_website": website,
            "er_call": er_call,
            "emergency_referral": self.clinic.emergency_referral,
            "lunch_end": _spoken_time(self.clinic.lunch_break.end_time()) if self.clinic.lunch_break else "",
            **extra,
        }
        return template.format_map(_Default(values))

    def now(self) -> datetime:
        if self._fixed_now is not None:
            return self._fixed_now
        return datetime.now(ZoneInfo(self.clinic.timezone))

    def set_clock(self, at: datetime | None) -> None:
        """Pin the clinic clock (for replayable tests); None goes back to real time."""
        self._fixed_now = at

    def sees_species(self, species: str) -> bool:
        """True if the clinic treats this species (clinic.species_seen; empty = any). 'cats' matches 'cat'."""
        if not self.clinic.species_seen or not species.strip():
            return True
        return _species_key(species) in {_species_key(s) for s in self.clinic.species_seen}

    def species_refusal(self, species: str) -> str:
        seen = " and ".join(self.clinic.species_seen)
        return (f"Not recorded: the clinic only sees {seen}, not a {species}. Kindly explain that, and suggest a "
                "general veterinary practice. If it sounds like an emergency, give the emergency referral.")

    def say(self, template: str) -> str:
        """A line spoken by code right now: like fill(), plus {next_open} ("tomorrow at 8 AM")."""
        return self.fill(template, next_open=self.next_open_phrase())

    def next_open_phrase(self, at: datetime | None = None) -> str:
        at = at or self.now()
        if self.at_lunch(at):
            return f"today at {_spoken_time(self.clinic.lunch_break.end_time())}"
        for days in range(0, 8 + len(self.clinic.holidays)):
            day = at + timedelta(days=days)
            window = _parse_hours(self.clinic.hours.get(day.strftime("%A").lower(), ""))
            if window is None or self.holiday(day) is not None:
                continue
            start = window[0]
            if days == 0 and at.time() >= start:
                continue  # already opened (or closed) today
            when = "today" if days == 0 else "tomorrow" if days == 1 else f"on {day.strftime('%A')}"
            return f"{when} at {_spoken_time(start)}"
        return "when we're next open"

    def placeholder_warnings(self) -> list[str]:
        """Settings that still hold sample values; checked when the agent starts."""
        out = []
        h = self.clinic.emergency_hospital
        if not (h and h.name and h.phone):
            if not self.clinic.emergency_website:
                out.append("neither clinic.emergency_hospital nor clinic.emergency_website is set: after-hours "
                           "emergencies have no referral")
        elif "555" in re.sub(r"\D", "", h.phone)[3:6] or "PLACEHOLDER" in h.name.upper():
            out.append(f"clinic.emergency_hospital looks like sample data ({h.name}, {h.phone})")
        if self.clinic.name.lower().startswith("example") or "555" in re.sub(r"\D", "", self.clinic.phone)[3:6]:
            out.append(f"clinic name or phone looks like sample data ({self.clinic.name}, {self.clinic.phone})")
        return out

    def holiday(self, at: datetime | date | None = None) -> Holiday | None:
        """The holiday on this day, if the clinic has listed one."""
        at = at or self.now()
        day = at.date() if isinstance(at, datetime) else at
        return next((h for h in self.clinic.holidays if h.matches(day)), None)

    def is_open(self, at: datetime | None = None) -> bool:
        """Within today's opening hours, and not a holiday. The lunch break counts as open (emergencies are
        still transferred); use at_lunch() for whether staff take other calls."""
        at = at or self.now()
        if self.holiday(at) is not None:
            return False
        spec = self.clinic.hours.get(at.strftime("%A").lower(), "")
        window = _parse_hours(spec)
        if window is None:
            return False
        start, end = window
        return start <= at.time() < end

    def lunch_window(self, at: datetime | None = None) -> tuple[time, time] | None:
        """Today's lunch break, clipped to opening hours; None if there is none today (e.g. Saturday closes at noon)."""
        at = at or self.now()
        lb = self.clinic.lunch_break
        hours = _parse_hours(self.clinic.hours.get(at.strftime("%A").lower(), ""))
        if lb is None or hours is None or self.holiday(at) is not None:
            return None
        start, end = max(lb.start_time(), hours[0]), min(lb.end_time(), hours[1])
        return (start, end) if start < end else None

    def at_lunch(self, at: datetime | None = None) -> bool:
        """Open, but the team is on their lunch break: only emergencies are transferred."""
        at = at or self.now()
        window = self.lunch_window(at)
        return window is not None and self.is_open(at) and window[0] <= at.time() < window[1]

    def status(self, at: datetime | None = None) -> Literal["open", "lunch", "closed"]:
        at = at or self.now()
        if not self.is_open(at):
            return "closed"
        return "lunch" if self.at_lunch(at) else "open"

    def flow_ids(self) -> list[str]:
        return [f.id for f in self.flows]

    def question_ids(self) -> list[str]:
        seen: list[str] = []
        for f in self.flows:
            for q in f.questions:
                if q.id not in seen:
                    seen.append(q.id)
        return seen

    # ---- prompt ------------------------------------------------------------

    def _messages_section(self) -> str:
        m = self.messages
        boxes = "\n".join(f"- {b.id}: {b.name}" + (f". For: {b.covers}" if b.covers else "") for b in m.mailboxes)
        text = (
            "\n<messages>\nMessages replace the clinic's voicemail. Staff see them in an inbox, sorted by mailbox:\n"
            + boxes + "\n"
            f"If none fits, use {m.default_id()}. A message's topic is a few words; message is one or two "
            "sentences in the caller's own words, with the pet's name and what they need.\n"
            f'When you tell a caller someone will call them back, say the team will call "{m.callback_when_open}" '
            "while the clinic is open, or \""
            + m.callback_when_closed.replace("{next_open}", "<when the clinic next opens, from the call context>")
            + '" when it is closed'
            + (f', or "{self.fill(m.callback_at_lunch)}" during the lunch break' if self.clinic.lunch_break else "")
            + ". Never promise any other time.\n"
        )
        if m.voice_messages:
            text += (
                "When the caller asks to leave a message or voicemail, or wants to explain something at length "
                "for staff, call record_voice_message. Don't say anything with it: the clinic system tells the "
                "caller to go ahead, and you get their words when they finish. Their exact words and recording "
                "are saved with the message automatically, so don't read them back. Then ask if there's anything "
                "to add, confirm the callback number if needed, and call take_message with a topic, mailbox, "
                "urgency and a short summary. If the message describes an emergency or same-day problem, handle "
                "it as you would if they had told you directly.\n"
            )
        return text + "</messages>"

    def render_system_prompt(self) -> str:
        c = self.clinic
        out: list[str] = []
        out.append(
            f"You are {c.agent_name}, the automated phone assistant for {c.name}, a veterinary clinic. "
            "Callers reach you when the front desk transfers them. Your job is to understand why they are "
            "calling, gather the information the veterinary team needs, recognize emergencies, and hand "
            "off to staff when needed. Your words are converted to speech, and the caller's speech reaches "
            "you as a transcript, which may contain recognition errors; if something sounds odd, confirm it."
            + (f" Your name is pronounced \"{c.agent_name_say}\", so a caller saying it to you may be transcribed "
               "that way." if c.agent_name_say and c.agent_name_say != c.agent_name else "")
        )
        out.append("\n<voice_style>\n" + _bullets(self.style) + "\n</voice_style>")
        out.append("\n<rules>\n" + _bullets(self.rules) + "\n</rules>")
        if self.decision_rules:
            out.append(
                "\n<decision_rules>\nMake decisions the same way on every call. Follow these steps exactly.\n"
                + "\n".join(f"{i}. {r}" for i, r in enumerate(self.decision_rules, 1))
                + "\n</decision_rules>"
            )

        info = [f"Name: {c.name}", f"Phone: {c.phone}", f"Address: {c.address}"]
        info.append("Hours: " + "; ".join(f"{d.title()} {h}" for d, h in c.hours.items()))
        if c.holidays:
            info.append("Closed all day on these holidays: " + "; ".join(
                (f"{h.name} ({h.date})" if h.name else h.date) for h in c.holidays))
        if c.lunch_break:
            info.append(f"Lunch break: {c.lunch_break.start} to {c.lunch_break.end} on days the clinic is open "
                        "then. During lunch only emergencies are transferred to staff; everything else is a message.")
        info.append(f"After-hours emergencies: {c.emergency_referral}")
        if c.species_seen:
            info.append("Species seen: " + ", ".join(c.species_seen))
        if c.services:
            info.append("Services: " + ", ".join(c.services))
        for p in c.policies:
            info.append(f"Policy: {p}")
        out.append("\n<clinic_info>\n" + "\n".join(info) + "\n</clinic_info>")

        nc = self.new_clients
        if nc.say or nc.guidance:
            lines = []
            if nc.say:
                lines.append(
                    "New clients talk to a person while the clinic is open (not at lunch): transfer them. At lunch or "
                    "when closed, their callback request is recorded and the request_appointment result gives you "
                    f"this to tell them (say it naturally, in your own voice): \"{self.fill(nc.say)}\""
                )
            fees = []
            if nc.registration_fee:
                fees.append(f"New client registration fee: {nc.registration_fee}.")
            if nc.appointment_prepayment:
                fees.append(f"Appointment prepayment: {nc.appointment_prepayment}.")
            lines += fees or ["You don't know the amounts. If asked, say the team will go over them when they call."]
            lines += nc.guidance
            out.append("\n<new_clients>\n" + "\n".join(f"- {line}" for line in lines) + "\n</new_clients>")

        flows: list[str] = []
        for f in self.flows:
            lines = [f'<flow id="{f.id}" name="{f.name}">', f"Use when: {f.when}"]
            for i, q in enumerate(f.questions, 1):
                line = f'{i}. [{q.id}] Ask: "{q.ask}"'
                if q.guidance:
                    line += f" Guidance: {q.guidance}"
                lines.append(line)
            if f.completion:
                lines.append(f"When done: {f.completion.strip()}")
            lines.append("</flow>")
            flows.append("\n".join(lines))
        out.append(
            "\n<flows>\nPick the flow that matches the caller's reason. Ask its questions in order, one at a "
            "time, rephrasing naturally. Skip any question the caller already answered or that the records "
            "answer. A caller can have more than one reason; handle each in turn.\n\n"
            + "\n\n".join(flows)
            + "\n</flows>"
        )

        t = self.triage
        out.append(
            "\n<triage>\nClassify urgency with these examples. When unsure between two levels, choose the more urgent.\n"
            "Emergency:\n" + _bullets(t.emergency) + "\nSame day:\n" + _bullets(t.same_day)
            + "\nRoutine:\n" + _bullets(t.routine) + "\n</triage>"
        )

        out.append(
            "\n<emergencies>\nIf the caller describes anything at the emergency level, stop routine questions. "
            "If the clinic is open (including the lunch break), briefly say you're connecting them and call "
            "transfer_to_staff with urgency \"emergency\". If the clinic is closed, give the after-hours emergency referral clearly, offer to "
            "repeat it, and do not keep them on the line longer than needed. During the lunch break never tell the "
            "caller to go to an emergency hospital or give the emergency referral: if the emergency transfer doesn't "
            "go through, take an urgent message with take_message (urgency emergency).\n</emergencies>"
        )

        out.append(
            "\n<tools>\n"
            "- The first user message holds call context from the clinic's system (caller ID match, pets on file, "
            "current time, whether the clinic is open). It is not spoken by the caller.\n"
            "- Use lookup_client if the caller ID didn't match their record: ask for the phone number on their "
            "account (or, if they don't know it, their last name and their cat's name).\n"
            "- Use request_appointment when a visit is needed but you are not offering specific times "
            "(booking is off, the visit type isn't bookable, or the booking tools tell you to). Staff will call back.\n"
            "- Use take_message for anything that needs a staff callback. Choose the mailbox from <messages>.\n"
            + (
                "- take_message, and request_appointment for a caller who isn't on file, record only after the "
                "callback number has been read back to the caller. If it hasn't, the tool tells you the exact words "
                "to say; say them, and call the tool again with callback_confirmed true once the caller says yes. "
                "For clients on file, staff use the number in their record, so don't ask for one.\n"
                if self.keypad.confirm_callback
                else ""
            )
            + "- Use transfer_to_staff when the caller asks for a person, for emergencies while open, or when you "
            "can't help. Say a short sentence first, because the transfer happens right after you speak.\n"
            "- When the caller is done, say goodbye and call end_call with the summary in the same turn.\n"
            "</tools>"
        )
        out.append(self._messages_section())
        if self.keypad.enabled:
            out.append(
                "\n<keypad>\n"
                "Callers can enter numbers on their phone keypad. Keyed entries reach you as "
                "\"[caller keyed in: 4105550142]\". When you ask for a phone number (account or callback), say they "
                "can say it or enter it on the keypad.\n"
                + (
                    f"Pressing {self.keypad.operator_key} on its own means the caller wants a person. While the clinic "
                    "is open the system transfers them straight away; otherwise it reaches you as \"[caller pressed "
                    f"{self.keypad.operator_key} to reach a person]\": treat it exactly like a spoken request for a "
                    "person.\n"
                    if self.keypad.operator_key
                    else ""
                )
                + (
                    "The clinic system reads each keyed number back to the caller and asks if it's right; that line "
                    "appears as your own turn. Wait for the caller to confirm before you use the number. If they say "
                    "it's wrong, ask them to enter it again. If the entry was too short, the caller has already been "
                    "asked to enter the full number.\n"
                    if self.keypad.confirm
                    else "The digits are exact, so use them as given (don't read them back digit by digit unless the "
                    "caller asks). If a keyed entry is too short to be a phone number, ask again.\n"
                )
                + "</keypad>"
            )
        if self.booking.enabled and self.booking.types:
            b = self.booking
            types = "\n".join(
                f"- {t.key}: {t.name}" + (f". Use for: {t.when}" if t.when else "")
                + (f" (species: {', '.join(t.species)})" if t.species else "")
                for t in b.types
            )
            never = ", ".join(b.never_book) or "anything not listed"
            out.append(
                "\n<booking>\nYou can request a specific appointment time for these visit types only:\n" + types + "\n"
                f"Never offer times for: {never}. For those, take a message.\n"
                "Steps: confirm which pet and the visit type, ask what days and times suit them, call find_slots, "
                f"read back at most {b.max_slots_offered} options in plain words, and let the caller choose. Then call "
                "request_slot with the chosen slot id, a short chief complaint, and any other times that would work.\n"
                "Every request waits for staff approval. Always say the time is requested and the team will confirm "
                "by phone or text. Never say an appointment is booked or confirmed.\n"
                "Only routine visits can be requested this way. If the booking tools refuse, follow the instruction "
                "they give.\n</booking>"
            )
        if self.phrases:
            out.append(
                "\n<phrases>\nAt these moments, say exactly this sentence (fill in the parts in square brackets). "
                "You may add a short sentence of your own before or after it, but don't change it.\n"
                + "\n".join(f'- {p.when}: "{self.fill(p.say)}"' for p in self.phrases)
                + "\n</phrases>"
            )
        # An example that uses a tool which is switched off would teach the model to call it.
        examples = [e for e in self.examples
                    if self.messages.voice_messages or "record_voice_message" not in e.exchange]
        if examples:
            out.append(
                "\n<examples>\nThese show the expected order and tone. They are examples, not scripts to repeat.\n\n"
                + "\n\n".join(f"<example title=\"{e.title}\">\n{e.exchange.strip()}\n</example>" for e in examples)
                + "\n</examples>"
            )
        if self.closing.say_hint:
            out.append(f"\n<closing>\n{self.closing.say_hint}\n</closing>")
        return "\n".join(out)


def load_script(path: str | Path) -> Script:
    return Script.model_validate(yaml.safe_load(Path(path).read_text()))


class _Default(dict):
    def __missing__(self, key: str) -> str:  # leave unknown placeholders blank
        return ""


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items)


_TIME_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([AaPp][Mm])")


def _spoken_time(t: time) -> str:
    h = t.hour % 12 or 12
    ampm = "AM" if t.hour < 12 else "PM"
    return f"{h} {ampm}" if t.minute == 0 else f"{h}:{t.minute:02d} {ampm}"


def _parse_hours(spec: str) -> tuple[time, time] | None:
    found = _TIME_RE.findall(spec)
    if len(found) != 2:
        return None

    return _to_time(*found[0]), _to_time(*found[1])


def _to_time(h: str, m: str, ampm: str) -> time:
    hour = int(h) % 12 + (12 if ampm.lower() == "pm" else 0)
    return time(hour, int(m or 0))
