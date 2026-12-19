"""SIP smoke test: no cloud services. Answers, beeps, echoes the caller, then transfers.

Use it to check registration, audio in both directions, and blind transfer
against the real PBX before adding speech and Claude.
"""

from __future__ import annotations

import asyncio
import logging
import math
import struct

from ..callerid import CallerId, caller_id_from_number
from ..speech import SAMPLE_RATE

log = logging.getLogger(__name__)


def tone(freq: float = 660.0, ms: int = 400, volume: float = 0.3) -> bytes:
    n = SAMPLE_RATE * ms // 1000
    amp = int(32767 * volume)
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / SAMPLE_RATE))) for i in range(n))


class EchoSession:
    def __init__(self, sink, control, caller_id: CallerId, transfer_target: str = "", echo_seconds: float = 10.0,
                 pims=None):
        self.sink = sink
        self.control = control
        self.caller_id = caller_id
        self.pims = pims
        self.identities: list[CallerId] = [caller_id]
        self.keyed: list[str] = []  # completed keypad entries
        self._digits = ""
        self.transfer_target = transfer_target
        self.echo_seconds = echo_seconds
        self.received_bytes = 0
        self.outcome = ""
        self._echo = False
        self._task: asyncio.Task | None = None
        self._done = asyncio.Event()

    async def start(self) -> None:
        log.info("echo test: call from %s", self.caller_id.describe())
        self.sink.write(tone(660) + b"\x00" * 1600 + tone(880))
        self._task = asyncio.create_task(self._run())
        await self._report_lookup(self.caller_id)

    def feed_dtmf(self, digit: str) -> None:
        """Log keypad entries; '#' or 10 digits completes one and looks it up like a caller ID."""
        log.info("echo test: keypad %r", digit)
        if digit == "*":
            self._digits = ""
            return
        if digit.isdigit():
            self._digits += digit
        if digit == "#" or len(self._digits) >= 10:
            entry, self._digits = self._digits, ""
            self.keyed.append(entry)
            log.info("echo test: keyed in %s", entry or "(nothing)")
            if entry:
                asyncio.ensure_future(self._report_lookup(caller_id_from_number(entry, source="keypad")))

    async def caller_identified(self, cid: CallerId) -> None:
        log.info("echo test: caller ID update -> %s", cid.describe())
        self.identities.append(cid)
        self.caller_id = cid
        await self._report_lookup(cid)

    async def _report_lookup(self, cid: CallerId) -> None:
        """Show who the real agent would think is calling (PIMS lookup by caller ID)."""
        if self.pims is None:
            return
        if not cid.external:
            log.info("echo test: %s is not a phone number; the agent would ask the caller", cid.number or "no caller ID")
            return
        try:
            matches = await self.pims.find_clients_by_phone(cid.number)
        except Exception as exc:
            log.warning("echo test: PIMS lookup failed: %s", exc)
            return
        names = ", ".join(f"{c.first_name} {c.last_name} ({c.id})" for c in matches) or "no client on file"
        log.info("echo test: PIMS lookup for %s -> %s", cid.number, names)

    def feed_audio(self, pcm: bytes) -> None:
        self.received_bytes += len(pcm)
        if self._echo:
            self.sink.write(pcm)

    async def _run(self) -> None:
        await asyncio.sleep(1.2)
        self._echo = True
        await asyncio.sleep(self.echo_seconds)
        self._echo = False
        log.info("echo test: received %.1f s of caller audio", self.received_bytes / (SAMPLE_RATE * 2))
        if self.transfer_target:
            self.outcome = "transferring"
            ok = await self.control.transfer(self.transfer_target)
            self.outcome = f"transfer {'succeeded' if ok else 'failed'}"
            if not ok:
                await self.control.hangup()
        else:
            self.outcome = "hung up after echo"
            await self.control.hangup()
        log.info("echo test: %s", self.outcome)
        self._done.set()

    async def caller_hung_up(self) -> None:
        if self.outcome == "transferring":
            return  # the PBX hangs up our leg once the transfer succeeds
        if self._task and not self._task.done():
            self._task.cancel()
            self.outcome = self.outcome or "caller hung up"
        log.info("echo test ended: %s (received %.1f s of audio)", self.outcome, self.received_bytes / (SAMPLE_RATE * 2))
        self._done.set()
