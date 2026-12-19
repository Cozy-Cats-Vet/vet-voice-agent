"""Speech-to-text and text-to-speech providers.

Audio everywhere in this package is 16-bit signed little-endian PCM, mono, 8 kHz
(the telephone rate), so no resampling is needed between SIP and the providers.
"""

from __future__ import annotations

from typing import AsyncIterator, Awaitable, Callable, Protocol

SAMPLE_RATE = 8000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2  # 320 bytes per 20 ms frame


class SpeechToText(Protocol):
    on_utterance: Callable[[str], Awaitable[None]] | None
    on_speech_started: Callable[[], Awaitable[None]] | None

    async def start(self) -> None: ...

    def feed(self, pcm: bytes) -> None: ...

    async def close(self) -> None: ...


class TextToSpeech(Protocol):
    def synthesize(self, text: str) -> AsyncIterator[bytes]: ...

    async def aclose(self) -> None: ...
