"""A small read-only Asterisk Manager Interface (AMI) client on asyncio streams.

AMI is a line protocol on TCP 5038: blocks of `Key: Value` lines ending with a blank line. This logs in,
hands every event block to a callback, and pings the UCM so a dead connection (UCM reboot, cable pulled) is
noticed instead of waiting forever. `run_forever` reconnects after any failure.

Use a least-privilege AMI user on the UCM: read = call,cdr and no write permissions, so this can watch calls
but never place, hang up or change them. During the overlap with the old call-pop relay, give this one its
own AMI user.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections.abc import Awaitable, Callable

log = logging.getLogger("vetagent.callpop.ami")

EventHandler = Callable[[dict], Awaitable[None] | None]


class AmiError(ConnectionError):
    pass


def parse_block(lines: list[str]) -> dict:
    block: dict = {}
    for line in lines:
        key, sep, value = line.partition(":")
        if sep:
            block[key.strip()] = value.strip()
    return block


class AmiClient:
    def __init__(self, host: str, port: int, username: str, secret: str, on_event: EventHandler, *,
                 login_timeout_s: float = 15, ping_interval_s: float = 20, idle_timeout_s: float = 60,
                 retry_delay_s: float = 5):
        self.host, self.port, self.username, self.secret = host, port, username, secret
        self.on_event = on_event
        self.login_timeout_s = login_timeout_s
        self.ping_interval_s = ping_interval_s
        self.idle_timeout_s = idle_timeout_s
        self.retry_delay_s = retry_delay_s
        self.connected = False
        self.last_error = ""
        self._ids = itertools.count(1)
        self._writer: asyncio.StreamWriter | None = None

    async def _read_block(self, reader: asyncio.StreamReader) -> dict | None:
        lines: list[str] = []
        while True:
            raw = await reader.readline()
            if not raw:
                return None
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line:
                lines.append(line)
            elif lines:
                return parse_block(lines)

    async def _send(self, action: str, **fields: str) -> None:
        text = f"Action: {action}\r\nActionID: vetagent-{next(self._ids)}\r\n"
        text += "".join(f"{k}: {v}\r\n" for k, v in fields.items()) + "\r\n"
        self._writer.write(text.encode())
        await self._writer.drain()

    async def run_once(self) -> None:
        """Connect, log in and dispatch events until the connection ends. Raises on any failure."""
        reader, self._writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port),
                                                      self.login_timeout_s)
        try:
            await asyncio.wait_for(self._login(reader), self.login_timeout_s)
            self.connected = True
            self.last_error = ""
            log.info("AMI connected to %s:%s as %s", self.host, self.port, self.username)
            pinger = asyncio.create_task(self._ping_loop())
            try:
                await self._event_loop(reader)
            finally:
                pinger.cancel()
        finally:
            self.connected = False
            self._writer.close()

    async def _login(self, reader: asyncio.StreamReader) -> None:
        banner = await reader.readline()  # "Asterisk Call Manager/X.Y.Z", not part of any block
        if not banner:
            raise AmiError("connection closed before the AMI banner")
        await self._send("Login", Username=self.username, Secret=self.secret, Events="on")
        while True:
            block = await self._read_block(reader)
            if block is None:
                raise AmiError("connection closed during login")
            if "Response" in block:
                if block["Response"] != "Success":
                    raise AmiError(f"AMI login refused: {block.get('Message', block['Response'])}")
                return

    async def _event_loop(self, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                block = await asyncio.wait_for(self._read_block(reader), self.idle_timeout_s)
            except asyncio.TimeoutError:
                raise AmiError(f"nothing from the UCM for {self.idle_timeout_s:.0f}s (pings unanswered)") from None
            if block is None:
                raise AmiError("the UCM closed the AMI connection")
            if "Event" in block:
                try:
                    result = self.on_event(block)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:  # one bad event mustn't drop the connection
                    log.exception("call-pop event handler failed on %s", block.get("Event"))

    async def _ping_loop(self) -> None:
        while True:
            await asyncio.sleep(self.ping_interval_s)
            try:
                await self._send("Ping")
            except (OSError, RuntimeError):
                return  # the read loop notices the dead connection

    async def run_forever(self) -> None:
        log.info("AMI: watching %s:%s", self.host, self.port)
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc) or type(exc).__name__
                log.warning("AMI connection problem: %s; retrying in %ss", self.last_error, self.retry_delay_s)
            await asyncio.sleep(self.retry_delay_s)
