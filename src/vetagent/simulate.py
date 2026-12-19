"""Text-mode simulator: talk to the agent by typing, no phone or speech services needed.

Uses the real Claude model, the real script and safety net, and the configured
PIMS (mock by default). Useful for tuning script.yaml before making test calls.
"""

from __future__ import annotations

import asyncio
import sys
from typing import AsyncIterator, Awaitable, Callable

import anthropic

from .callerid import caller_id_from_number
from .config import Settings
from .pims import create_pims
from .script import load_script
from .session import CallSession


class TypedSTT:
    def __init__(self):
        self.on_utterance: Callable[[str], Awaitable[None]] | None = None
        self.on_speech_started: Callable[[], Awaitable[None]] | None = None

    async def start(self) -> None: ...

    def feed(self, pcm: bytes) -> None: ...

    async def close(self) -> None: ...

    async def say(self, text: str) -> None:
        if self.on_utterance:
            await self.on_utterance(text)


class PrintedTTS:
    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        print(f"\033[36magent:\033[0m {text}", flush=True)
        return
        yield b""  # makes this an async generator

    async def aclose(self) -> None: ...


class NullSink:
    def write(self, pcm: bytes) -> None: ...

    def clear(self) -> None: ...

    def pending_ms(self) -> float:
        return 0.0


class ConsoleControl:
    def __init__(self, transfer_ok: bool):
        self.transfer_ok = transfer_ok

    async def transfer(self, target: str) -> bool:
        print(f"\033[33m[transfer to {target}: {'connected' if self.transfer_ok else 'FAILED'}]\033[0m")
        return self.transfer_ok

    async def hangup(self) -> None:
        print("\033[33m[agent hung up]\033[0m")


async def simulate(settings: Settings, caller: str, transfer_ok: bool) -> None:
    script = load_script(settings.resolve(settings.script))
    stt = TypedSTT()
    session = CallSession(
        settings=settings,
        script=script,
        pims=create_pims(settings),
        llm_client=anthropic.AsyncAnthropic(),
        stt=stt,
        tts=PrintedTTS(),
        sink=NullSink(),
        control=ConsoleControl(transfer_ok),
        caller_number=caller,
        transfer_target=settings.sip.transfer_target if settings.sip else "sip:frontdesk",
    )
    print(f"[call from {caller or 'unknown number'} - type what the caller says; Ctrl-D to hang up;\n"
          " '/callerid 4105550142' simulates the PBX handing the call to a new caller (attended transfer);\n"
          " '/keys 4105550142#' presses phone keys]")
    await session.start()

    loop = asyncio.get_running_loop()
    finished = asyncio.create_task(session.wait_finished())
    while not finished.done():
        line_task = loop.run_in_executor(None, sys.stdin.readline)
        done, _ = await asyncio.wait({finished, line_task}, return_when=asyncio.FIRST_COMPLETED)
        if finished in done:
            break
        line = line_task.result()
        if not line:  # EOF = caller hangs up
            await session.caller_hung_up()
            break
        line = line.strip()
        if line.startswith("/callerid"):
            min_digits = settings.sip.min_external_digits if settings.sip else 10
            new = caller_id_from_number(line.split(maxsplit=1)[1] if " " in line else "", min_digits,
                                        source="p-asserted-identity")
            print(f"\033[33m[PBX caller ID update: {new.describe()}]\033[0m")
            await session.caller_identified(new)
        elif line.startswith("/keys"):
            for key in line[5:].strip():
                session.feed_dtmf(key)
        elif line:
            await stt.say(line)
    log_dir = settings.resolve(settings.call_log_dir)
    print(f"[call ended: {session.outcome or 'ended'}; log written to {log_dir}]")
