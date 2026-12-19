"""Load runtime settings (settings.yaml) with ${ENV_VAR} interpolation."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

_ENV_RE = re.compile(r"\$\{([A-Z0-9_]+)\}")


class SipSettings(BaseModel):
    registrar: str
    domain: str
    username: str
    auth_username: str = ""
    password: str = ""
    realm: str = "*"  # the PBX's digest realm; "*" answers any realm's challenge
    local_port: int = 5062
    transfer_target: str
    max_concurrent_calls: int = 4
    log_level: int = 3
    # Caller IDs shorter than this are internal extensions (front desk, IVR), not the caller's phone.
    min_external_digits: int = 10
    # Addresses allowed to send calls (the PBX). Empty = the registrar's address. Calls from anywhere else
    # are refused, because the agent trusts the caller ID that arrives with a call.
    allowed_sources: list[str] = Field(default_factory=list)


class LlmSettings(BaseModel):
    model: str = "claude-sonnet-5-5"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    max_tokens: int = 2048
    server_side_fallback: bool = True
    request_timeout_s: float = 20


class SttSettings(BaseModel):
    provider: Literal["deepgram"] = "deepgram"
    api_key: str = ""
    model: str = "nova-3"
    language: str = "en-US"
    endpointing_ms: int = 300
    utterance_end_ms: int = 1000
    keyterms: list[str] = Field(default_factory=list)


class TtsSettings(BaseModel):
    provider: Literal["deepgram"] = "deepgram"
    api_key: str = ""
    voice: str = "aura-2-thalia-en"


class NectarVetSettings(BaseModel):
    host: str = "https://qa.nectar.vet"  # sandbox; production is https://app.nectarvet.com
    client_id: str = ""
    client_secret: str = ""
    clinic_code: str = ""  # X-Clinic-Name; sandbox clinic is 8z85zc
    employee_id: str = ""  # NectarVet staff user the AI's call notes are filed under
    communication_type: str = "PHONE"  # communication note type key
    location: str = ""  # metaLocation for multi-location clinics; blank for single-location


class PimsSettings(BaseModel):
    provider: Literal["mock", "nectarvet"] = "mock"
    mock_data: str = "config/mock_pims.yaml"
    nectarvet: NectarVetSettings = Field(default_factory=NectarVetSettings)


class WebSettings(BaseModel):
    """The call-records web page (python -m vetagent web)."""

    # No sign-in and no TLS here: the clinic's reverse proxy does TLS and limits access to clinic IPs.
    # Keep it bound to 127.0.0.1 (proxy on this machine) or firewall the port so only the proxy can reach it.
    host: str = "127.0.0.1"
    port: int = 8080
    forwarded_allow_ips: str = "127.0.0.1"  # proxy address(es) trusted for X-Forwarded-For/Proto ("*" = any)
    page_size: int = 50
    inbox_db: str = "logs/inbox.sqlite"  # which messages staff marked read
    public_url: str = ""  # the page's address through the reverse proxy, for links in alerts
    allowed_hosts: list[str] = Field(default_factory=list)  # Host names the page answers to (empty = any)
    # Script section: edit script.yaml in the browser. Anyone who can reach the page can change what the agent
    # says, so limit /admin at the proxy if not every clinic computer should, or turn it off.
    script_editor: bool = True
    script_history_dir: str = "config/script-history"  # earlier versions, kept on every save
    # Optional link from each call to its record in the phone system (recording, PBX transcript).
    # Placeholders: {call_ref} (SIP Call-ID), {caller_number}, {date} (YYYY-MM-DD), {time} (HH:MM:SS), {started_iso}
    recording_link: str = ""


class CallPopSettings(BaseModel):
    """Call pop in the portal (/callpop): watch the PBX's AMI for incoming calls and pop them up for the front desk."""

    enabled: bool = False
    ami_host: str = ""
    ami_port: int = 5038
    ami_username: str = ""
    ami_secret: str = ""  # secret, from .env; the AMI user needs read = call,cdr and no write
    # Which calls pop up: a DialBegin to this extension, and/or inbound calls on these trunks (one pop per call,
    # ring groups included). Set at least one. Trunk names are the part of the channel before "-",
    # e.g. "trunk_3" in "PJSIP/trunk_3-00000045".
    watch_extension: str = ""
    watch_trunks: list[str] = Field(default_factory=list)
    # Link to a client's record in the practice system; {client_id} is filled in. Blank = no link.
    record_url: str = ""
    lookup: bool = True  # look callers up in the PIMS and show names and pets
    lookup_timeout_s: float = 5
    keep_recent: int = 10  # calls kept in memory for a page that opens later
    log_events: bool = False  # log every AMI event at debug level, to check field names against the UCM
    test_button: bool = False  # a "Test pop" button on the page that fakes a call (no phone needed)


class ChatAlertRoute(BaseModel):
    """Where alerts go during one part of the day, and which calls produce them."""

    google_chat_webhook_url: str = ""  # secret, from .env; blank = no alerts in this period
    urgencies: list[Literal["emergency", "same_day", "routine"]] = Field(default_factory=lambda: ["emergency", "same_day"])
    kinds: list[Literal["message", "unfinished", "appointment", "booking"]] = Field(
        default_factory=lambda: ["message", "unfinished", "appointment", "booking"])
    emergency_calls: bool = True  # also alert after a call with emergency signs, even if transferred or referred
    include_details: bool = True  # caller, pet, callback number and message text; False = urgency, mailbox and link only


class AlertSettings(BaseModel):
    """Google Chat alerts: one route while the clinic is open, another while it's closed (by when the call started)."""

    open_hours: ChatAlertRoute = Field(default_factory=ChatAlertRoute)
    after_hours: ChatAlertRoute = Field(default_factory=ChatAlertRoute)
    thread: Literal["day", "none"] = "day"  # "day": one Chat thread per day; "none": every alert starts a new thread
    timeout_s: float = 10.0
    retry_delay_s: float = 2.0


class Settings(BaseModel):
    sip: SipSettings | None = None
    llm: LlmSettings = Field(default_factory=LlmSettings)
    stt: SttSettings = Field(default_factory=SttSettings)
    tts: TtsSettings = Field(default_factory=TtsSettings)
    pims: PimsSettings = Field(default_factory=PimsSettings)
    web: WebSettings = Field(default_factory=WebSettings)
    alerts: AlertSettings = Field(default_factory=AlertSettings)
    callpop: CallPopSettings = Field(default_factory=CallPopSettings)
    script: str = "config/script.yaml"
    call_log_dir: str = "logs/calls"
    keep_call_records_days: int = 0  # 0 = keep forever; otherwise records and audio older than this are deleted
    base_dir: Path = Path(".")

    def resolve(self, path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() else self.base_dir / p


def load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=VALUE lines; existing env vars win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _interpolate(value):
    if isinstance(value, str):
        return _ENV_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _interpolate(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_interpolate(v) for v in value]
    return value


def load_settings(path: str | Path) -> Settings:
    path = Path(path).resolve()
    base_dir = path.parent.parent if path.parent.name == "config" else path.parent
    load_dotenv(base_dir / ".env")
    raw = yaml.safe_load(path.read_text()) or {}
    settings = Settings.model_validate(_interpolate(raw))
    settings.base_dir = base_dir
    return settings
