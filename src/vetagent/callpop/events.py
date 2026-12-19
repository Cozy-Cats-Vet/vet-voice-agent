"""Decide which AMI events are incoming calls worth popping up.

Two ways to match, usable together (but a call can then match twice):

- watch_extension: a DialBegin whose destination channel is this extension. A ring group rings every member
  at once, one event each, so this only sees calls that ring that one phone.
- watch_trunks: a DialBegin whose *source* channel is one of these trunks, i.e. an inbound call that the UCM
  answered on the trunk and is now ringing somewhere inside. One pop per call: a ring group's events all
  share the source channel and are collapsed. Outbound calls have the trunk as the destination, so they never
  match (an earlier Newchannel-based version of the old relay popped the clinic's own number on outbound calls).

Each call pops once per rule: a call that rings for a long time, rolls over to another ring group or is
transferred makes more DialBegin events, but they share the call's Linkedid (or, on an old Asterisk, its source
channel), so they are recognised until the caller's channel hangs up.

Asterisk sends either `Event: Dial` with `SubEvent: Begin` and a `Destination` field (older), or
`Event: DialBegin` with a `DestChannel` field (newer, what the clinic's UCM sends). Both are handled.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

# "PJSIP/105-00000012" -> "105", "PJSIP/trunk_3-00000045" -> "trunk_3". Names containing "-" aren't supported:
# the first "-" separates the name from Asterisk's channel counter.
CHANNEL_NAME_RE = re.compile(r"/([A-Za-z0-9_]+)-")

# Asterisk's various spellings of "no caller name".
UNKNOWN_NAMES = {"", "unknown", "<unknown>", "cid:unavailable", "anonymous"}

# A call pops once per rule until its caller's channel hangs up. If that Hangup is missed (AMI reconnect), the
# entry is dropped after this long anyway.
MAX_CALL_S = 4 * 3600


def channel_name(channel: str | None) -> str | None:
    m = CHANNEL_NAME_RE.search(channel or "")
    return m.group(1) if m else None


def caller_name(event: dict) -> str | None:
    raw = (event.get("CallerIDName") or "").strip()
    return None if raw.lower() in UNKNOWN_NAMES else raw


def is_dial_begin(event: dict) -> bool:
    name = event.get("Event")
    return name == "DialBegin" or (name == "Dial" and event.get("SubEvent") == "Begin")


@dataclass
class IncomingCall:
    number: str
    name: str | None
    source: str  # "extension:105" or "trunk:trunk_3": which rule matched
    channel: str = ""


@dataclass
class CallMatcher:
    watch_extension: str | None = None
    watch_trunks: set[str] = field(default_factory=set)
    max_call_s: float = MAX_CALL_S
    clock: callable = time.monotonic
    _seen: dict[str, tuple[float, str]] = field(default_factory=dict)  # "rule|call" -> (first seen, source channel)

    def match(self, event: dict) -> list[IncomingCall]:
        """The calls this event announces: none for most events, two if both rules match."""
        if event.get("Event") == "Hangup":
            self._hung_up(event.get("Channel") or "")
            return []
        if not is_dial_begin(event):
            return []
        number = (event.get("CallerIDNum") or event.get("CallerID") or "").strip()
        if not number or number.lower() in UNKNOWN_NAMES:
            number = "Unknown"
        name = caller_name(event)
        source = event.get("Channel") or ""
        call_key = (event.get("Linkedid") or "").strip() or source
        calls = []
        if self.watch_extension:
            dest = event.get("Destination") or event.get("DestChannel") or ""
            if channel_name(dest) == str(self.watch_extension) and self._first_sighting(f"ext|{call_key}", source):
                calls.append(IncomingCall(number, name, f"extension:{self.watch_extension}", dest))
        if self.watch_trunks:
            trunk = channel_name(source)
            if trunk in self.watch_trunks and self._first_sighting(f"trunk|{call_key}", source):
                calls.append(IncomingCall(number, name, f"trunk:{trunk}", source))
        return calls

    def _first_sighting(self, key: str, source: str) -> bool:
        now = self.clock()
        cutoff = now - self.max_call_s
        for k in [k for k, (at, _) in self._seen.items() if at < cutoff]:
            del self._seen[k]
        if key in self._seen:
            return False
        self._seen[key] = (now, source)
        return True

    def _hung_up(self, channel: str) -> None:
        if channel:
            for k in [k for k, (_, src) in self._seen.items() if src == channel]:
                del self._seen[k]
