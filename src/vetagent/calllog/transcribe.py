"""Transcribe one finished recording with Deepgram's pre-recorded (batch) API.

Replaces call-log's local faster-whisper engine. One HTTPS POST per recording with the audio as the body;
the answer has the whole transcript, word timings and, with `utterances`, speaker-labelled turns.

Privacy: every request sends `mip_opt_out=true` (the audio is not used to train Deepgram's models) and the
configured `redact` options (by default `pci`: card numbers read out on the phone are masked).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode

import httpx

from ..config import CallLogSettings

log = logging.getLogger("vetagent.calllog.transcribe")

LISTEN_URL = "https://api.deepgram.com/v1/listen"
CONTENT_TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".gsm": "audio/gsm"}
MAX_BYTES = 500 * 1024 * 1024


class TranscriptionError(Exception):
    pass


@dataclass
class Transcript:
    text: str  # one line per turn: "Speaker 1: ..." ("Channel 1: ..." with multichannel)
    utterances: list[dict] = field(default_factory=list)  # {"start", "end", "speaker", "text"}
    duration: float | None = None
    model: str = ""
    engine: str = "deepgram"


def request_params(cfg: CallLogSettings, keyterms: list[str]) -> list[tuple[str, str]]:
    params = [
        ("model", cfg.deepgram_model),
        ("language", cfg.language),
        ("smart_format", "true"),
        ("punctuate", "true"),
        ("utterances", "true"),
        ("mip_opt_out", "true"),
    ]
    params.append(("multichannel", "true") if cfg.multichannel else ("diarize", "true"))
    params += [("redact", r) for r in cfg.redact]
    params += [("keyterm", k) for k in dict.fromkeys(keyterms + cfg.keyterms) if k.strip()]
    return params


def speaker_label(utt: dict, multichannel: bool, channel_names: tuple[str, str]) -> str:
    if multichannel:
        ch = utt.get("channel", 0)
        return channel_names[ch] if ch in (0, 1) else f"Channel {ch + 1}"
    sp = utt.get("speaker")
    return f"Speaker {sp + 1}" if isinstance(sp, int) else "Speaker"


def parse_response(body: dict, cfg: CallLogSettings, channel_names: tuple[str, str] = ("Channel 1", "Channel 2")) -> Transcript:
    results = body.get("results") or {}
    meta = body.get("metadata") or {}
    utterances = []
    for u in results.get("utterances") or []:
        text = (u.get("transcript") or "").strip()
        if text:
            utterances.append({"start": float(u.get("start", 0)), "end": float(u.get("end", 0)),
                               "speaker": speaker_label(u, cfg.multichannel, channel_names), "text": text})
    utterances.sort(key=lambda u: u["start"])
    if utterances:
        text = "\n".join(f"{u['speaker']}: {u['text']}" for u in utterances)
    else:  # no utterance split (very short audio): fall back to the plain channel transcripts
        text = "\n".join((ch.get("alternatives") or [{}])[0].get("transcript", "").strip()
                         for ch in results.get("channels") or []).strip()
    model = ""
    info = meta.get("model_info") or {}
    if info:
        first = next(iter(info.values()))
        model = f"{first.get('name', '')} {first.get('version', '')}".strip()
    duration = meta.get("duration")
    return Transcript(text=text, utterances=utterances, duration=float(duration) if duration is not None else None,
                      model=model or cfg.deepgram_model)


async def transcribe(path: str, cfg: CallLogSettings, api_key: str, client: httpx.AsyncClient,
                     keyterms: list[str] | None = None) -> Transcript:
    if not api_key:
        raise TranscriptionError("no Deepgram key (stt.api_key / DEEPGRAM_API_KEY)")
    p = Path(path)
    try:
        size = p.stat().st_size
        if size == 0:
            raise TranscriptionError("the recording is empty")
        if size > MAX_BYTES:
            raise TranscriptionError(f"the recording is too large to send ({size // 1_000_000} MB)")
        audio = await asyncio.to_thread(p.read_bytes)
    except OSError as exc:
        raise TranscriptionError(f"could not read the recording: {exc}") from exc
    url = f"{LISTEN_URL}?{urlencode(request_params(cfg, keyterms or []))}"
    headers = {"Authorization": f"Token {api_key}",
               "Content-Type": CONTENT_TYPES.get(p.suffix.lower(), "application/octet-stream")}
    try:
        r = await client.post(url, content=audio, headers=headers, timeout=cfg.request_timeout_s)
    except httpx.HTTPError as exc:
        raise TranscriptionError(f"Deepgram unreachable: {type(exc).__name__}: {exc}") from exc
    if r.status_code != 200:
        detail = r.text[:300].replace("\n", " ")
        raise TranscriptionError(f"Deepgram answered {r.status_code}: {detail}")
    try:
        body = r.json()
    except ValueError as exc:
        raise TranscriptionError("Deepgram sent something that isn't JSON") from exc
    return parse_response(body, cfg)
