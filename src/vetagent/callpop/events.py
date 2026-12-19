"""Decide which AMI events are incoming calls worth popping up.

Two ways to match, usable together (but a call can then match twice):

- watch_extension: a DialBegin whose destination channel is this extension. A ring group rings every member
  at once, one event each, so this only sees calls that ring that one phone.
- watch_trunks: a DialBegin whose *source* channel is one of these trunks, i.e. an inbound call that the UCM
  answered on the trunk and is now ringing somewhere inside. One pop per call: a ring group's events all
  share the source channel and are collapsed. Outbound calls have the trunk as the destination, so they never
  match (an earlier Newchannel-based version of the old relay popped the clinic's own number on outbound calls).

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

DEDUP_WINDOW_S = 30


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
    dedup_window_s: float = DEDUP_WINDOW_S
    clock: callable = time.monotonic
    _seen: dict[str, float] = field(default_factory=dict)

    def match(self, event: dict) -> list[IncomingCall]:
        """The calls this event announces: none for most events, two if both rules match."""
        if not is_dial_begin(event):
            return []
        number = (event.get("CallerIDNum") or event.get("CallerID") or "").strip()
        if not number or number.lower() in UNKNOWN_NAMES:
            number = "Unknown"
        name = caller_name(event)
        calls = []
        if self.watch_extension:
            dest = event.get("Destination") or event.get("DestChannel") or ""
            if channel_name(dest) == str(self.watch_extension):
                calls.append(IncomingCall(number, name, f"extension:{self.watch_extension}", dest))
        if self.watch_trunks:
            source = event.get("Channel") or ""
            trunk = channel_name(source)
            if trunk in self.watch_trunks and self._first_sighting(source):
                calls.append(IncomingCall(number, name, f"trunk:{trunk}", source))
        return calls

    def _first_sighting(self, channel: str) -> bool:
        now = self.clock()
        cutoff = now - self.dedup_window_s
        for ch in [c for c, at in self._seen.items() if at < cutoff]:
            del self._seen[ch]
        if channel in self._seen:
            return False
        self._seen[channel] = now
        return True
