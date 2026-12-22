"""Tools Claude can call during a call, and the per-call state they act on."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .pims import AppointmentRequest, Client, PimsClient, Slot
from .pims.base import Patient, normalize_phone
from .script import BookingType, Script, spell_digits

log = logging.getLogger(__name__)

URGENCY = ["emergency", "same_day", "routine"]
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
PARTS_OF_DAY = {"any": (0, 24), "morning": (0, 12), "afternoon": (12, 17), "evening": (17, 24)}


_SPOKEN_DIGIT = {w: str(i) for i, w in enumerate("zero one two three four five six seven eight nine".split())}
_SPOKEN_DIGIT["oh"] = "0"
_DIGIT_RUN = re.compile(
    r"\b(?:\d|zero|oh|one|two|three|four|five|six|seven|eight|nine)\b(?:[\s,.()-]+\b(?:\d|zero|oh|one|two|three"
    r"|four|five|six|seven|eight|nine)\b)*|\d[\d\s().-]{8,}\d",
    re.I,
)


def spoken_numbers(text: str) -> set[str]:
    """Phone numbers (last 10 digits) spoken in a line: "four one zero, five five five, ..." or "410-555-0142"."""
    out = set()
    for m in _DIGIT_RUN.finditer(text):
        digits = "".join(_SPOKEN_DIGIT.get(t.lower(), t) for t in re.findall(r"\d|[a-z]+", m.group(0), re.I))
        if len(digits) >= 10:
            out.add(digits[-10:])
    return out


@dataclass
class CallState:
    caller_number: str
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    client: Client | None = None
    candidates: list[Client] = field(default_factory=list)
    model_refused: bool = False  # the model declined to continue; the session falls back to fixed lines
    identified_by: str = ""  # how state.client was matched: caller ID, phone number, last name and cat's name
    transcript: list[tuple[str, str]] = field(default_factory=list)  # (speaker, text)
    requests: list[dict] = field(default_factory=list)
    red_flags: list[str] = field(default_factory=list)
    transfer: dict | None = None  # set when a hand-off to staff is requested
    end: dict | None = None  # set when the call should end
    urgency: str = "routine"
    offered_slots: dict[str, dict] = field(default_factory=dict)  # slot id -> {slot, type_key, patient_id}
    requested_patients: set[str] = field(default_factory=set)
    caller_internal: bool = False  # caller ID is a PBX extension (staff transferred the call)
    caller_id_events: list[dict] = field(default_factory=list)  # what the PBX told us, in order
    read_back: set[str] = field(default_factory=set)  # numbers (last 10 digits) spoken back to the caller
    transfer_failed: bool = False  # a transfer to staff was tried on this call and didn't go through
    new_client_message_ok: bool = False  # after an unanswered transfer, a new client may leave a callback request
    actions: list[dict] = field(default_factory=list)  # everything the agent did, in order, for the call record
    transcript_at: list[float] = field(default_factory=list)  # seconds from call start, one per transcript line
    listen_requested: bool = False  # record_voice_message was called; the session starts listening
    voice_message: dict | None = None  # caller's recorded words not yet attached to a message
    voice_audio: bytearray = field(default_factory=bytearray)  # their voice for that message (8 kHz PCM)
    message_audio: dict[int, bytes] = field(default_factory=dict)  # request index -> caller's voice

    def elapsed(self) -> float:
        return round((datetime.now(timezone.utc) - self.started_at).total_seconds(), 1)

    def add_line(self, who: str, text: str) -> None:
        self.transcript.append((who, text))
        self.transcript_at.append(self.elapsed())
        if who == "agent" and not text.endswith("[interrupted]"):
            # A number the agent read back in its own words counts as read back, so the caller isn't asked twice
            # when the tool then checks for a read-back (Sonnet vs Haiku benchmark, Dec 2026).
            self.read_back.update(spoken_numbers(text))

    def add_action(self, kind: str, **detail) -> None:
        self.actions.append({"at_s": self.elapsed(), "kind": kind, **detail})

    @property
    def callback_number(self) -> str:
        return "" if self.caller_internal else normalize_phone(self.caller_number)

    def note_urgency(self, level: str) -> None:
        if level in URGENCY and URGENCY.index(level) < URGENCY.index(self.urgency):
            self.urgency = level

    def transcript_text(self) -> str:
        return "\n".join(f"{who}: {text}" for who, text in self.transcript)


def tool_definitions(script: Script) -> list[dict]:
    """Tool schemas. Deterministic (stable order and content) so the prompt cache holds."""
    flow_ids = script.flow_ids()
    urgency = {"type": "string", "enum": URGENCY}
    tools = [
        {
            "name": "lookup_client",
            "description": (
                "Find the caller's own record. Use when the caller ID didn't match, or the caller gives a different "
                "phone number. Give the phone number on the account (with their first name if several people share "
                "it). Without a phone number, give their last name AND their cat's name."
            ),
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "phone": {"type": "string", "description": "Phone number on the account, any format."},
                    "last_name": {"type": "string"},
                    "first_name": {"type": "string"},
                    "pet_name": {"type": "string", "description": "One of their cats' names, as the caller said it."},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
        {
            "name": "request_appointment",
            "description": (
                "Record an appointment request for staff to confirm. Does not book a time. Call once the flow's "
                "questions are answered, then tell the caller the team will confirm."
            ),
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "patient_name": {"type": "string"},
                    "patient_id": {"type": "string", "description": "From the records, if known."},
                    "species": {"type": "string", "description": "e.g. cat, dog. From the records or the caller."},
                    "visit_type": {"type": "string", "description": "e.g. sick visit, wellness exam, vaccines."},
                    "urgency": urgency,
                    "preferred_times": {"type": "string", "description": "Caller's preferred days and times."},
                    "notes": {"type": "string", "description": "Symptoms and triage answers, briefly."},
                    "new_client": {"type": "boolean", "description": "The caller says they've never been to the clinic."},
                    "callback_number": {
                        "type": "string",
                        "description": "Needed only when the caller isn't on file. Empty string to use the caller ID.",
                    },
                    "callback_confirmed": {
                        "type": "boolean",
                        "description": (
                            "True only after you said the tool's read-back sentence and the caller said it's right. "
                            "Don't read the number back or ask about it yourself first: call with false and the "
                            "tool gives you the exact sentence to say."
                        ),
                    },
                },
                "required": ["patient_name", "species", "visit_type", "urgency", "preferred_times", "notes", "new_client",
                             "callback_number", "callback_confirmed"],
                "additionalProperties": False,
            },
        },
        {
            "name": "take_message",
            "description": (
                "Leave a message for staff to call the client back (billing, records, refills, questions you can't "
                "answer). A voice message the caller just recorded is attached automatically."
            ),
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "A few words, e.g. 'Refill: methimazole for Miso'."},
                    "mailbox": {"type": "string", "enum": script.messages.mailbox_ids() or ["front_desk"]},
                    "message": {"type": "string", "description": "One or two sentences in the caller's words."},
                    "callback_number": {
                        "type": "string",
                        "description": "Number to call back. Empty string to use the caller ID.",
                    },
                    "callback_confirmed": {
                        "type": "boolean",
                        "description": (
                            "True only after you said the tool's read-back sentence and the caller said it's right. "
                            "Don't read the number back or ask about it yourself first: call with false and the "
                            "tool gives you the exact sentence to say."
                        ),
                    },
                    "urgency": urgency,
                },
                "required": ["topic", "mailbox", "message", "callback_number", "callback_confirmed", "urgency"],
                "additionalProperties": False,
            },
        },
        {
            "name": "transfer_to_staff",
            "description": (
                "Transfer the call to the front desk. Use for emergencies while the clinic is open, when the caller "
                "asks for a person, or when you can't help. Say one short sentence before calling this; the "
                "transfer happens as soon as you finish speaking."
            ),
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "One line for the staff member who picks up."},
                    "urgency": urgency,
                },
                "required": ["reason", "urgency"],
                "additionalProperties": False,
            },
        },
        {
            "name": "end_call",
            "description": "End the call after saying goodbye. Call in the same turn as the goodbye, with a summary for the medical record.",
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "flow": {"type": "string", "enum": flow_ids},
                    "urgency": urgency,
                    "summary": {"type": "string", "description": "Two to four sentences for the medical record."},
                    "answers": {
                        "type": "array",
                        "description": "Answers to the flow's questions, by question id.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "question_id": {"type": "string"},
                                "answer": {"type": "string"},
                            },
                            "required": ["question_id", "answer"],
                            "additionalProperties": False,
                        },
                    },
                    "outcome": {"type": "string", "description": "e.g. appointment requested, message taken, info given."},
                },
                "required": ["flow", "urgency", "summary", "answers", "outcome"],
                "additionalProperties": False,
            },
        },
    ]
    if script.messages.voice_messages:
        tools.append({
            "name": "record_voice_message",
            "description": (
                "Let the caller leave a message in their own words, like voicemail. The clinic system tells them to "
                "go ahead and listens until they finish; their words come back to you then. Say nothing with this call."
            ),
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {"about": {"type": "string", "description": "What the message is about, if known."}},
                "required": ["about"],
                "additionalProperties": False,
            },
        })
    return tools + booking_tool_definitions(script)


def booking_tool_definitions(script: Script) -> list[dict]:
    b = script.booking
    if not (b.enabled and b.types):
        return []
    urgency = {"type": "string", "enum": URGENCY}
    return [
        {
            "name": "find_slots",
            "description": (
                "Find open appointment times for a bookable visit type, for a pet on the caller's file. "
                "Returns slot ids with times to read to the caller. Only routine visits qualify; the tool refuses "
                "otherwise and says what to do instead."
            ),
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "visit_type": {"type": "string", "enum": [t.key for t in b.types]},
                    "patient_id": {"type": "string", "description": "The pet's id from the records."},
                    "urgency": urgency,
                    "earliest_date": {"type": "string", "description": "YYYY-MM-DD, if the caller gave one."},
                    "latest_date": {"type": "string", "description": "YYYY-MM-DD, if the caller gave one."},
                    "days": {
                        "type": "array",
                        "items": {"type": "string", "enum": WEEKDAYS},
                        "description": ("Weekdays the caller asked for, e.g. \"Tuesday or Wednesday\" -> "
                                        "[\"tuesday\", \"wednesday\"]. Only those days are searched. Empty list "
                                        "if they have no preference."),
                    },
                    "part_of_day": {"type": "string", "enum": list(PARTS_OF_DAY)},
                },
                # days is required: optional, it was left out and the same search was repeated 8-11 times a call.
                "required": ["visit_type", "patient_id", "urgency", "days", "part_of_day"],
                "additionalProperties": False,
            },
        },
        {
            "name": "request_slot",
            "description": (
                "Request one of the slots find_slots returned. Creates a pending request that staff must approve; "
                "it is not a confirmed booking."
            ),
            "strict": True,
            "input_schema": {
                "type": "object",
                "properties": {
                    "slot_id": {"type": "string", "description": "An id from the latest find_slots result, e.g. S2."},
                    "urgency": urgency,
                    "chief_complaint": {"type": "string", "description": "Reason for the visit, one line."},
                    "alternative_times": {"type": "string", "description": "Other times the caller said would work."},
                    "notes": {"type": "string", "description": "Anything staff should know, briefly."},
                },
                "required": ["slot_id", "urgency", "chief_complaint"],
                "additionalProperties": False,
            },
        },
    ]


TERMINAL_TOOLS = {"transfer_to_staff", "end_call"}
PAUSE_TOOLS = {"record_voice_message"}
MAX_SEARCHES_PER_TURN = 2  # find_slots calls between two caller lines; more get the last answer back  # the model's turn ends; the session takes over until the caller finishes


class ToolRefused(Exception):
    """A safeguard stopped a tool. The message tells the model what to do instead."""


class BookingRefused(ToolRefused):
    """A safeguard blocked a booking."""


class ToolExecutor:
    def __init__(self, pims: PimsClient, state: CallState, script: Script | None = None):
        self.pims = pims
        self.state = state
        self.script = script
        self._refusals: dict[tuple[str, str], int] = {}
        self._last_search = ""
        self._search_turn = -1  # caller-line count at the last find_slots call
        self._turn_searches = 0  # find_slots calls since the caller last spoke

    async def run(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        """Run a tool. Returns (result text, is_error)."""
        handler = getattr(self, f"_t_{name.lower()}", None)
        if handler is None:
            return f"Unknown tool {name!r}. Available: lookup_client, request_appointment, take_message, transfer_to_staff, end_call.", True
        try:
            result, refused = await handler(args), False
        except ToolRefused as exc:
            log.info("%s refused: %s", name, exc)
            result, refused = str(exc), True
        except Exception as exc:  # report to the model instead of failing the call
            log.exception("tool %s failed", name)
            # The details stay in our log; the model only needs to know it didn't work.
            result, refused = "That didn't work because of a system problem. Apologize briefly and offer to take a message instead.", True
        if refused:
            # The same call refused again: say so plainly, so the model changes what the refusal asked for
            # instead of resending it until the tool rounds run out (Sonnet vs Haiku benchmark, Dec 2026).
            key = (name.lower(), json.dumps(args, sort_keys=True, default=str))
            self._refusals[key] = self._refusals.get(key, 0) + 1
            if self._refusals[key] > 1:
                result = ("You already made exactly this call and it was refused. Don't repeat it unchanged: do what "
                          "the refusal says. " + result)
        self.state.add_action("tool", tool=name.lower(), args=args, result=result, refused=refused)
        return result, refused

    async def _t_lookup_client(self, args: dict) -> str:
        """Find the caller's own record. A name alone never returns anything, so callers can't fish for who
        is a client; when it doesn't come down to exactly one record, the reply names nobody."""
        phone, last = (args.get("phone") or "").strip(), (args.get("last_name") or "").strip()
        first, pet = (args.get("first_name") or "").strip().lower(), (args.get("pet_name") or "").strip().lower()
        if phone:
            found, how = await self.pims.find_clients_by_phone(phone), "phone number"
            if last:
                found = [c for c in found if c.last_name.lower() == last.lower()]
        elif last and pet:
            found, how = await self.pims.find_clients_by_name(last), "last name and cat's name"
        else:
            raise ToolRefused(
                "Not searched: a name alone isn't enough. Ask for the phone number on their account (they can say "
                "it or key it in). If they don't know it, ask for their cat's name and search with last name and "
                "cat's name.")
        if first:
            found = [c for c in found if c.first_name.lower() == first] or (found if len(found) == 1 else [])
        if pet:
            found = [c for c in found if any(p.name.lower() == pet for p in c.patients)]
        if len(found) == 1:
            self.state.client = found[0]
            self.state.identified_by = how
            return describe_clients(found)
        self.state.candidates = found
        if len(found) > 1:
            return ("Several records match. Don't read out or guess any names. Ask the caller's first name (and "
                    "their cat's name if needed), then call lookup_client again with those added.")
        return ("No single record matches. Don't say whether anyone by that name or number is a client. If they "
                "think they're on file, offer to try the phone number on their account; otherwise continue as a "
                "caller who isn't on file.")

    def _same_day_instruction(self) -> str:
        """What to do with a same-day problem: transfer while open, urgent message when closed."""
        if self.script.is_open() and not self.script.at_lunch() and not self.state.transfer_failed:
            return ("Same-day problems go to staff while the clinic is open: say the same-day transfer sentence and "
                    "call transfer_to_staff with urgency same_day.")
        if self.state.transfer_failed and self.script.is_open() and not self.script.at_lunch():
            return ("Nobody answered the last transfer. Offer to try the team again (say the same-day transfer "
                    "sentence and call transfer_to_staff with urgency same_day), or to take an urgent message: "
                    "take_message with urgency same_day and the symptoms in the caller's words, and the team will "
                    "call back as soon as possible.")
        if self.state.transfer_failed:
            why, when = "the transfer didn't go through", "as soon as possible"
        elif self.script.is_open():  # lunch break
            why, when = "the team is on their lunch break", self.script.say(self.script.messages.callback_at_lunch)
        else:
            why, when = "the clinic is closed", "as soon as possible"
        worse = (" Don't send them to an emergency hospital (not during lunch); if the cat gets worse, they should "
                 "call back." if self.script.at_lunch() else
                 " If the cat gets worse, they should go to the emergency hospital.")
        return (f"Because {why}, call take_message with urgency same_day, including the symptoms in the caller's "
                f"words, and tell them the team will call back {when}.{worse}")

    async def _t_request_appointment(self, args: dict) -> str:
        self.state.note_urgency(args.get("urgency", "routine"))
        if self.state.urgency == "same_day":
            raise ToolRefused("Not recorded. " + self._same_day_instruction())
        species = args.get("species", "")
        if self.state.client and args.get("patient_id"):
            pet = next((p for p in self.state.client.patients if p.id == args["patient_id"]), None)
            species = pet.species if pet and pet.species else species  # the record wins over the model
        if not self.script.sees_species(species):
            raise ToolRefused(self.script.species_refusal(species))
        on_file = self.state.client is not None
        if not on_file and args.get("new_client"):
            self._new_client_goes_to_staff()
        if on_file:
            # Staff call back on the number in the client's record; nothing to confirm.
            args = {k: v for k, v in args.items() if k not in ("callback_number", "callback_confirmed")}
            new_client = False
        else:
            number, confirmed = self._confirm_callback(args, "request_appointment")
            if not number:
                raise ToolRefused(
                    "Not recorded yet: this caller isn't on file, so staff need a callback number. Ask for one "
                    "(they can say it or enter it on the keypad), then call request_appointment again with it."
                )
            args = {**args, "callback_number": number, "callback_confirmed": confirmed}
            new_client = bool(args.get("new_client"))
        self.state.requests.append({"type": "appointment", **args, "new_client": new_client, "client_on_file": on_file})
        result = "Appointment request recorded for staff to confirm."
        nc = self.script.new_clients
        if new_client and nc.say:
            return f"{result} This is a new client. Tell them: \"{self.script.fill(nc.say)}\""
        return result + " Tell the caller the team will call or text to confirm a time."

    def _new_client_goes_to_staff(self) -> None:
        """The clinic's rule: a new client talks to a person while the clinic is open (staff register them and take
        payment). Raises with what to do instead; returns when a callback request is right (lunch, closed, or the
        caller chose a message after an unanswered transfer)."""
        if not self.script.is_open() or self.script.at_lunch() or self.state.new_client_message_ok:
            return
        if self.state.transfer_failed:
            self.state.new_client_message_ok = True
            raise ToolRefused(
                "Not recorded yet. Nobody answered the last transfer. Offer to try the team again (say the transfer "
                "sentence and call transfer_to_staff with urgency routine), or to have the team call them back: if "
                "they choose the callback, call request_appointment again with the same details.")
        raise ToolRefused(
            "Not recorded. New clients talk to a person while the clinic is open, so the team can register them. "
            "Say \"Okay, I'll connect you with a member of our team now. One moment.\" and call transfer_to_staff "
            "with urgency routine. Don't offer times or quote fees.")

    def _confirm_callback(self, args: dict, tool: str) -> tuple[str, bool]:
        """The callback number to record, once it has been read back to the caller. Raises until then."""
        given = normalize_phone(args.get("callback_number") or "")
        number = given or self.state.callback_number
        kp = self.script.keypad
        if not (kp.confirm_callback and number):
            return number, False
        if not (args.get("callback_confirmed") and number in self.state.read_back):
            self.state.read_back.add(number)
            template = kp.confirm_say if given else kp.callback_caller_id_say
            say = template.format(digits=spell_digits(number))
            raise ToolRefused(
                "Not recorded yet: the callback number hasn't been confirmed. Say exactly this, and nothing "
                f"else about the number: \"{say}\" If the caller says yes, call {tool} again with the "
                "same details and callback_confirmed true. If they give a different number, call it with "
                "that number and callback_confirmed false."
            )
        return number, True

    async def _t_take_message(self, args: dict) -> str:
        self.state.note_urgency(args.get("urgency", "routine"))
        number, confirmed = self._confirm_callback(args, "take_message")
        msgs = self.script.messages if self.script else None
        mailbox = args.get("mailbox", "")
        if msgs and mailbox not in msgs.mailbox_ids():
            mailbox = msgs.default_id()
        args = {**args, "mailbox": mailbox, "callback_number": number, "callback_confirmed": confirmed}
        voice = self.attach_voice_message(args)
        result = f"Message recorded. Callback number: {args['callback_number'] or 'unknown - ask for one'}."
        if voice:
            result += " The caller's own words" + (" and recording are" if voice.get("audio") else " are") + " attached."
        return result

    def attach_voice_message(self, request: dict) -> dict | None:
        """Record a message request, with the caller's pending voice message (words and audio) if there is one."""
        s = self.state
        vm, s.voice_message = s.voice_message, None
        if vm:
            request = {**request, "verbatim": vm["text"], "voice_seconds": vm["duration_s"], "voice_ended_by": vm["ended_by"]}
            if s.voice_audio:
                s.message_audio[len(s.requests)] = bytes(s.voice_audio)
                vm["audio"] = True
            s.voice_audio = bytearray()
        s.requests.append({"type": "message", **request})
        return vm

    async def _t_record_voice_message(self, args: dict) -> str:
        if not (self.script and self.script.messages.voice_messages):
            raise ToolRefused("Voice messages are off. Take the message with take_message instead.")
        self.state.listen_requested = True
        return "Listening now. Say nothing more this turn; the caller's message will follow when they finish."

    async def _t_transfer_to_staff(self, args: dict) -> str:
        urgency = args.get("urgency", "routine")
        if self.script and not self.script.is_open():
            # Nobody is there after hours. Only an emergency may ring through, and only if the clinic set that up.
            if not (urgency == "emergency" and self.script.emergency_response.action_when_closed == "transfer"):
                self.state.note_urgency(urgency)
                if urgency == "emergency":
                    raise ToolRefused("Not transferred: the clinic is closed. Give the after-hours emergency referral "
                                      "exactly as written in your instructions.")
                how = ("call record_voice_message" if self.script.messages.voice_messages else "take the message with "
                       "take_message")
                line = self.script.say(self.script.fallbacks.staff_gone_home)
                raise ToolRefused(f'Not transferred: the clinic is closed and nobody is there. Say: "{line}" If they '
                                  f"want to leave one, {how}.")
        if self.script and urgency != "emergency" and self.script.at_lunch():
            # Staff don't answer during lunch; only emergencies ring through.
            self.state.note_urgency(urgency)
            how = ("call record_voice_message" if self.script.messages.voice_messages else "take the message with "
                   "take_message")
            line = self.script.say(self.script.clinic.lunch_break.say_when_transfer_requested)
            same_day = (" For a same-day problem, call take_message with urgency same_day and the symptoms in the "
                        "caller's words." if self.state.urgency == "same_day" else "")
            raise ToolRefused(f'Not transferred: the team is on their lunch break, and only emergencies are put '
                              f'through. Say: "{line}" If they want to leave one, {how}.{same_day}')
        self.state.note_urgency(urgency)
        self.state.transfer = args
        return "Transferring now."

    async def _t_end_call(self, args: dict) -> str:
        self.state.note_urgency(args.get("urgency", "routine"))
        self.state.end = args
        return "Call ending."


    # ---- booking (every request needs staff approval) ------------------------

    def _guard(self, type_key: str, patient_id: str, urgency: str) -> tuple[BookingType, Patient]:
        """Safeguards enforced in code. Raises BookingRefused with what to do instead."""
        b = self.script.booking if self.script else None
        if not b or not b.enabled:
            raise BookingRefused("Booking is turned off. Use request_appointment so staff can call back.")
        btype = b.type_by_key(type_key)
        if btype is None:
            raise BookingRefused(f"'{type_key}' can't be requested by phone. Take a message with take_message.")
        client = self.state.client
        if client is None:
            raise BookingRefused(
                "Times can only be requested for clients found in the records. Use lookup_client if they gave "
                "another number or name; otherwise take a message with take_message."
            )
        patient = next((p for p in client.patients if p.id == patient_id), None)
        if patient is None:
            names = ", ".join(f"{p.name} ({p.id})" for p in client.patients) or "none"
            raise BookingRefused(f"That pet isn't on this client's file. Pets on file: {names}. "
                                 "For a pet not on file, take a message.")
        if not self.script.sees_species(patient.species):
            raise BookingRefused(self.script.species_refusal(patient.species))
        if btype.species and patient.species.lower() not in [s.lower() for s in btype.species]:
            raise BookingRefused(f"{btype.name} can't be requested for a {patient.species}. Take a message.")
        level = self._effective_urgency(urgency)
        if level == "emergency":
            raise BookingRefused("This sounds like an emergency. Do not book. Follow the emergency instructions: "
                                 "transfer_to_staff with urgency emergency if the clinic is open, otherwise give "
                                 "the after-hours emergency referral.")
        if level not in b.allowed_urgencies:
            raise BookingRefused("Same-day problems aren't self-booked. " + self._same_day_instruction())
        if patient.id in self.state.requested_patients:
            raise BookingRefused(f"A time was already requested for {patient.name} on this call. "
                                 "Put any change in a message instead.")
        return btype, patient

    def _effective_urgency(self, stated: str) -> str:
        levels = [stated if stated in URGENCY else "routine", self.state.urgency]
        if self.state.red_flags:
            levels.append("emergency")
        return min(levels, key=URGENCY.index)

    async def _t_find_slots(self, args: dict) -> str:
        btype, patient = self._guard(args["visit_type"], args["patient_id"], args.get("urgency", "routine"))
        key = json.dumps(args, sort_keys=True, default=str)
        # Searches since the caller last spoke. A live run (lump, "any afternoon next week") still searched 8-11
        # times in a row with slightly different filters, so a third search in one turn gets no new search.
        turn = sum(1 for who, _ in self.state.transcript if who == "caller")
        self._turn_searches = self._turn_searches + 1 if self._search_turn == turn else 1
        self._search_turn = turn
        if self._turn_searches > MAX_SEARCHES_PER_TURN:
            if self.state.offered_slots:
                times = "; ".join(f"{sid}: {spoken_time(o['slot'].start.astimezone(self.script.now().tzinfo))}"
                                  for sid, o in self.state.offered_slots.items())
                return (f"Not searched: you already searched {MAX_SEARCHES_PER_TURN} times without talking to the "
                        f"caller. The latest times were {times}. Offer these to the caller now.")
            raise BookingRefused(f"Not searched: you already searched {MAX_SEARCHES_PER_TURN} times without talking "
                                 "to the caller. Ask the caller which days and times suit them, or use "
                                 "request_appointment so staff call back with options.")
        if key == self._last_search and self.state.offered_slots:
            times = "; ".join(f"{sid}: {spoken_time(o['slot'].start.astimezone(self.script.now().tzinfo))}"
                              for sid, o in self.state.offered_slots.items())
            return (f"Same search as before, same answer: {times}. Offer these to the caller now. Search again only "
                    "with different days, part of day or dates that the caller asked for.")
        self._last_search = key
        b = self.script.booking
        now = self.script.now()
        start = now + timedelta(minutes=b.min_lead_minutes)
        end = now + timedelta(days=b.search_days)
        tz = now.tzinfo
        if args.get("earliest_date"):
            d = _parse_date(args["earliest_date"])
            if d:
                start = max(start, datetime.combine(d, datetime.min.time(), tz))
        if args.get("latest_date"):
            d = _parse_date(args["latest_date"])
            if d:
                end = min(end, datetime.combine(d + timedelta(days=1), datetime.min.time(), tz))
        if start >= end:
            return "No dates to search: the requested range is in the past or beyond what can be booked. Ask for other dates."

        slots = await self.pims.find_open_slots(btype.pims_type_id, start, end, btype.duration_minutes)
        days = [d.lower() for d in args.get("days") or []]
        lo, hi = PARTS_OF_DAY.get(args.get("part_of_day", "any"), (0, 24))
        matching = [
            s for s in slots
            if (not days or WEEKDAYS[s.start.astimezone(tz).weekday()] in days)
            and lo <= s.start.astimezone(tz).hour < hi
        ]
        picked = _spread(matching, b.max_slots_offered, tz)
        intro = f"Open times for {patient.name}'s {btype.name.lower()}:"
        if not picked and slots:
            # Offer the nearest times instead of an empty answer: an empty answer made the model search again and
            # again with other filters, silently, until it ran out of tool rounds (Sonnet vs Haiku benchmark).
            picked = _spread(slots, b.max_slots_offered, tz)
            intro = (f"Nothing open matches the days or times asked for. The nearest open times for {patient.name}'s "
                     f"{btype.name.lower()} are below. Say that the times asked for are taken and offer these; don't "
                     "search again unless the caller names other days or times.")
        if not picked:
            return ("No open times in the booking window. Don't search again: use request_appointment so staff call "
                    "back with options.")
        self.state.offered_slots = {}
        lines = []
        for i, slot in enumerate(picked, 1):
            sid = f"S{i}"
            self.state.offered_slots[sid] = {"slot": slot, "type_key": btype.key, "patient_id": patient.id}
            who = f" with {slot.provider_name}" if slot.provider_name else ""
            lines.append(f"{sid}: {spoken_time(slot.start.astimezone(tz))}{who}")
        return (intro + "\n" + "\n".join(lines)
                + "\nOffer these, let the caller choose, then call request_slot.")

    async def _t_request_slot(self, args: dict) -> str:
        slot_id = str(args.get("slot_id", "")).strip().upper()
        offer = self.state.offered_slots.get(slot_id)
        if offer is None:
            raise BookingRefused("That slot id isn't from the latest find_slots result. Call find_slots again.")
        btype, patient = self._guard(offer["type_key"], offer["patient_id"], args.get("urgency", "routine"))
        slot: Slot = offer["slot"]

        # Re-check right before creating the request, so two callers can't take the same time.
        fresh = await self.pims.find_open_slots(
            btype.pims_type_id, slot.start - timedelta(minutes=1), slot.end + timedelta(minutes=1), btype.duration_minutes
        )
        if not any(f.start == slot.start and (slot.provider_id is None or f.provider_id == slot.provider_id) for f in fresh):
            self.state.offered_slots.pop(slot_id, None)
            raise BookingRefused("That time was just taken. Apologize and offer the other times, or call find_slots again.")

        notes = f"Requested by {self.script.clinic.agent_name}, the AI phone agent; needs staff approval."
        if args.get("notes"):
            notes += f" {args['notes']}"
        req = AppointmentRequest(
            client_id=self.state.client.id,
            patient_id=patient.id,
            type_id=btype.pims_type_id,
            type_name=btype.name,
            start=slot.start,
            end=slot.end,
            provider_id=slot.provider_id,
            chief_complaint=args.get("chief_complaint", ""),
            alternative_times=args.get("alternative_times", ""),
            staff_notes=notes,
            urgency=self._effective_urgency(args.get("urgency", "routine")),
        )
        request_id = await self.pims.create_appointment_request(req)
        self.state.requested_patients.add(patient.id)
        self.state.offered_slots = {}
        when = spoken_time(slot.start.astimezone(self.script.now().tzinfo))
        self.state.requests.append({
            "type": "booking",
            "urgency": self._effective_urgency(args.get("urgency", "routine")),
            "status": "pending_staff_approval",
            "request_id": request_id,
            "patient_id": patient.id,
            "patient_name": patient.name,
            "visit_type": btype.name,
            "start": slot.start.isoformat(),
            "provider": slot.provider_name,
            "chief_complaint": req.chief_complaint,
            "alternative_times": req.alternative_times,
        })
        return (f"Requested {when} for {patient.name}, pending staff approval. Tell the caller the time is requested, "
                "not confirmed, and the team will confirm by phone or text.")


def spoken_time(dt: datetime) -> str:
    return dt.strftime("%A, %B %-d at %-I:%M %p").replace(":00 ", " ")


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _spread(slots: list[Slot], n: int, tz) -> list[Slot]:
    """Pick up to n slots, preferring different days so the caller gets real choices."""
    picked: list[Slot] = []
    seen_days: set = set()
    for s in slots:
        day = s.start.astimezone(tz).date()
        if day not in seen_days:
            picked.append(s)
            seen_days.add(day)
        if len(picked) == n:
            return picked
    for s in slots:  # fewer distinct days than n: fill with other times
        if s not in picked:
            picked.append(s)
        if len(picked) == n:
            break
    return sorted(picked, key=lambda s: s.start)


def describe_clients(clients: list[Client]) -> str:
    """What the model may know about the caller's record: only what it needs to greet them, pick the right cat
    and fill in requests. Staff alerts, birth dates, visit history and appointment times stay out, so they
    can't be read to someone who isn't the client."""
    if not clients:
        return "No matching client found in the records."
    if len(clients) > 1:
        return ("Several clients share this phone number. Don't read out or guess any names. Ask the caller's "
                "first name, then call lookup_client with this phone number and their first name.")
    c = clients[0]
    pets = [
        {"id": p.id, "name": p.name, "species": p.species, "has_upcoming_appointment": bool(p.upcoming_appointments)}
        for p in c.patients
    ]
    return json.dumps(
        {"client_id": c.id, "name": f"{c.first_name} {c.last_name}", "pets": pets}, separators=(",", ":")
    )
