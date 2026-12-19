"""Deepgram streaming STT (websocket) and Aura TTS (HTTP streaming)."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import AsyncIterator, Awaitable, Callable
from urllib.parse import urlencode

import httpx
import websockets

from ..config import SttSettings, TtsSettings
from . import SAMPLE_RATE

log = logging.getLogger(__name__)

STT_URL = "wss://api.deepgram.com/v1/listen"
TTS_URL = "https://api.deepgram.com/v1/speak"


class DeepgramSTT:
    """Streams caller audio to Deepgram and reports complete utterances.

    An utterance ends when Deepgram marks speech_final (endpointing silence) or
    sends UtteranceEnd (backstop). SpeechStarted is used for barge-in.
    """

    def __init__(self, settings: SttSettings):
        if not settings.api_key:
            raise ValueError("Deepgram API key missing (stt.api_key / DEEPGRAM_API_KEY)")
        self.settings = settings
        self.on_utterance: Callable[[str], Awaitable[None]] | None = None
        self.on_speech_started: Callable[[], Awaitable[None]] | None = None
        self._audio: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=500)
        self._ws = None
        self._tasks: list[asyncio.Task] = []
        self._parts: list[str] = []

    def _url(self) -> str:
        s = self.settings
        params = [
            ("model", s.model),
            ("language", s.language),
            ("encoding", "linear16"),
            ("sample_rate", str(SAMPLE_RATE)),
            ("channels", "1"),
            ("interim_results", "true"),
            ("smart_format", "true"),
            ("vad_events", "true"),
            ("endpointing", str(s.endpointing_ms)),
            ("utterance_end_ms", str(s.utterance_end_ms)),
        ]
        params += [("keyterm", k) for k in s.keyterms]
        return f"{STT_URL}?{urlencode(params)}"

    async def start(self) -> None:
        self._ws = await websockets.connect(
            self._url(), additional_headers={"Authorization": f"Token {self.settings.api_key}"}
        )
        self._tasks = [
            asyncio.create_task(self._send_loop(), name="stt-send"),
            asyncio.create_task(self._recv_loop(), name="stt-recv"),
            asyncio.create_task(self._keepalive(), name="stt-keepalive"),
        ]

    def feed(self, pcm: bytes) -> None:
        try:
            self._audio.put_nowait(pcm)
        except asyncio.QueueFull:
            log.warning("STT audio queue full; dropping a frame")

    async def close(self) -> None:
        await self._audio.put(None)
        try:
            if self._ws is not None:
                await self._ws.send(json.dumps({"type": "CloseStream"}))
        except Exception:
            pass
        for t in self._tasks:
            t.cancel()
        if self._ws is not None:
            await self._ws.close()

    async def _send_loop(self) -> None:
        while True:
            chunk = await self._audio.get()
            if chunk is None:
                return
            # Batch ~100 ms per message to cut websocket overhead.
            buf = bytearray(chunk)
            while len(buf) < 1600 and not self._audio.empty():
                nxt = self._audio.get_nowait()
                if nxt is None:
                    await self._ws.send(bytes(buf))
                    return
                buf.extend(nxt)
            await self._ws.send(bytes(buf))

    async def _keepalive(self) -> None:
        while True:
            await asyncio.sleep(5)
            await self._ws.send(json.dumps({"type": "KeepAlive"}))

    async def _recv_loop(self) -> None:
        async for raw in self._ws:
            if isinstance(raw, bytes):
                continue
            msg = json.loads(raw)
            kind = msg.get("type")
            if kind == "SpeechStarted":
                if self.on_speech_started:
                    await self.on_speech_started()
            elif kind == "Results":
                alts = msg.get("channel", {}).get("alternatives", [])
                text = alts[0].get("transcript", "").strip() if alts else ""
                if msg.get("is_final") and text:
                    self._parts.append(text)
                if msg.get("speech_final"):
                    await self._flush()
            elif kind == "UtteranceEnd":
                await self._flush()

    async def _flush(self) -> None:
        if not self._parts:
            return
        text = " ".join(self._parts)
        self._parts = []
        if self.on_utterance:
            await self.on_utterance(text)


class DeepgramTTS:
    """Aura text-to-speech, streamed back as raw 8 kHz linear PCM."""

    def __init__(self, settings: TtsSettings):
        if not settings.api_key:
            raise ValueError("Deepgram API key missing (tts.api_key / DEEPGRAM_API_KEY)")
        self.settings = settings
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0),
            headers={"Authorization": f"Token {settings.api_key}"},
        )

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        params = {
            "model": self.settings.voice,
            "encoding": "linear16",
            "sample_rate": str(SAMPLE_RATE),
            "container": "none",
        }
        async with self._http.stream("POST", TTS_URL, params=params, json={"text": text}) as resp:
            resp.raise_for_status()
            async for chunk in resp.aiter_bytes():
                if chunk:
                    yield chunk

    async def aclose(self) -> None:
        await self._http.aclose()
