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
    # attended: the agent rings transfer_target itself and hands the caller over only once someone answers; if nobody
    # answers within transfer_ring_s the caller stays with the agent (message or try again). blind: REFER straight
    # away, and the phone system decides what happens if nobody answers.
    transfer_mode: Literal["attended", "blind"] = "attended"
    transfer_ring_s: float = 24.0  # about four rings (US ring cycle: 2 s on, 4 s off)
    # attended: the desk phone shows the caller's name, number and urgency while it rings (P-Asserted-Identity),
    # and whoever answers first hears one line (who, why) before the caller is connected.
    transfer_announce: bool = True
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


class ClefSettings(BaseModel):
    """Second emergency check on every caller line, with Clef-flash on Cloudflare Workers AI (clef.py)."""

    enabled: bool = False
    account_id: str = ""  # the 32-character Cloudflare Account ID
    api_token: str = ""  # token with Account > Workers AI > Read and Edit
    model: Literal["clef-flash", "clef"] = "clef-flash"
    api_base: str = "https://api.cloudflare.com/client/v4"
    threshold: float = 0.7  # p(emergency) at or above this counts as an emergency
    use_urgency_choice: bool = True  # also count it when Clef's urgency choice is "emergency"
    # When Clef's own urgency choice is same_day, p must reach this instead (None: no such rule).
    threshold_when_urgency_disagrees: float | None = 0.95
    # When it says routine, p must reach this (None: use threshold_when_urgency_disagrees).
    threshold_when_urgency_routine: float | None = 0.99
    hold_reply_ms: int = 600  # hold Claude's first spoken sentence this long for the check
    timeout_s: float = 3.0  # give up on a check after this; the phrase list and Claude still apply
    context_lines: int = 6  # transcript lines sent (the current caller line and the ones before it)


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
    read_only: bool = False  # lookups still hit the API; call notes and appointment requests are logged, not sent


class NectarVetMcpSettings(BaseModel):
    """Sign-in to NectarVet's MCP server as Ava's own account (pims/nectar_mcp.py). Only the two nectarvet-mcp-*
    commands use this so far; calls still go through pims.provider."""

    url: str = "https://cozycats.api.prod.nectar.vet/mcp"
    # Public address of docs/ava-mcp-client.json. Must equal the client_id inside that file.
    client_id: str = "https://cozy-cats-vet.github.io/vet-voice-agent/ava-mcp-client.json"
    redirect_uri: str = "http://127.0.0.1:8765/callback"  # must be listed in that file too; nothing listens there
    token_file: str = "auth/nectarvet-mcp.json"  # the saved sign-in: a secret, never commit it


class PimsSettings(BaseModel):
    provider: Literal["mock", "nectarvet"] = "mock"
    mock_data: str = "config/mock_pims.yaml"
    nectarvet: NectarVetSettings = Field(default_factory=NectarVetSettings)
    nectarvet_mcp: NectarVetMcpSettings = Field(default_factory=NectarVetMcpSettings)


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


class ReviewSettings(BaseModel):
    """Review of the agent's own calls after they end (review.py): free checks in code, plus a grade by Claude."""

    enabled: bool = False  # runs in `python -m vetagent web`; transcripts go to Claude (ANTHROPIC_API_KEY)
    use_claude: bool = True  # false: only the free checks in code
    model: str = "claude-sonnet-5-5"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    interval_s: float = 60  # how often new call records are looked for (each must be at least a minute old)


class CallLogSettings(BaseModel):
    """Staff calls (the old call-log project): transcribe and summarize every recording the UCM writes to the NAS.

    Runs inside `python -m vetagent web`. Recordings go to Deepgram (batch) and transcripts to Claude, so both
    keys must be set (stt.api_key and ANTHROPIC_API_KEY). See docs/calllog.md.
    """

    enabled: bool = False
    recordings_dir: str = "/mnt/recordings"  # the NAS share, mounted read-only; holds one folder per month
    month_dir_format: str = "%Y-%m"  # month folder names, e.g. 2026-12
    recording_glob: str = "**/*.wav"
    # UCM recording names: auto-<unix time>-<party A>-<party B>.wav. A party A starting with "+" is an inbound
    # caller; 2147483647 means no caller ID (an internal transfer leg); anything else is an outbound call.
    filename_regex: str = r"^auto-(?P<timestamp>\d+)-(?P<party_a>[^-]+)-(?P<party_b>[^-]+)\.\w+$"
    timestamp_format: str = "unix_epoch"  # or a strptime pattern read in the clinic's time zone
    db: str = "data/calllog/calllog.sqlite"
    # Finding finished recordings: a file counts as finished once its size hasn't changed for this many scans
    scan_interval_s: float = 15
    stable_scans: int = 4
    min_age_s: float = 30  # and it is at least this old
    stuck_after_s: float = 86400  # a file still growing after this long is marked failed
    month_grace_hours: float = 24  # after a new month starts, keep watching last month's folder this long
    backfill_months: int = 3  # this month plus the months before it, up to this many in all (1 = no backfill)
    backfill_scan_interval_s: float = 1800
    # Recordings on these extensions are the AI agent's own calls: it already keeps a transcript and summary
    agent_extensions: list[str] = Field(default_factory=list)
    min_seconds: float = 2  # shorter recordings (hang-ups) are skipped
    # Transcription (Deepgram pre-recorded API)
    deepgram_model: str = "nova-3"
    language: str = "en-US"
    multichannel: bool = False  # true if the UCM records caller and staff on separate stereo channels
    redact: list[str] = Field(default_factory=lambda: ["pci"])  # card numbers read out on the phone are masked
    keyterms: list[str] = Field(default_factory=list)  # extra words to listen for; stt.keyterms are added
    request_timeout_s: float = 300
    parallel: int = 2  # recordings sent to Deepgram at once
    max_attempts: int = 3
    retry_after_s: float = 300
    # Summaries (Claude)
    summary_model: str = "claude-sonnet-5-5"
    summary_effort: Literal["low", "medium", "high"] = "low"
    settle_s: float = 120  # wait this long after the last leg of a call is found before summarizing it
    # Joining the legs of a transferred call (needs callpop.ami_host: the same AMI login is used)
    group_window_s: float = 180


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


class TokenPrices(BaseModel):
    """US dollars per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write: float


class ReportSettings(BaseModel):
    """Prices for the Reports page's cost estimate (December 2026 list prices). Update them if prices change."""

    llm_default: TokenPrices = Field(default_factory=lambda: TokenPrices(input=2.0, output=10.0, cache_read=0.10,
                                                                         cache_write=2.50))
    llm_prices: dict[str, TokenPrices] = Field(default_factory=lambda: {
        "claude-sonnet-5-5": TokenPrices(input=2.0, output=10.0, cache_read=0.10, cache_write=2.50),
        "claude-haiku-5-5": TokenPrices(input=0.10, output=0.50, cache_read=0.01, cache_write=0.125),
    })
    stt_per_min: float = 0.0061  # Deepgram Nova-3 streaming $0.0048 + keyterm prompting $0.0013
    tts_per_1k_chars: float = 0.030  # Deepgram Aura-2
    default_days: int = 30  # the range shown when the page opens


class Settings(BaseModel):
    sip: SipSettings | None = None
    llm: LlmSettings = Field(default_factory=LlmSettings)
    clef: ClefSettings = Field(default_factory=ClefSettings)
    stt: SttSettings = Field(default_factory=SttSettings)
    tts: TtsSettings = Field(default_factory=TtsSettings)
    pims: PimsSettings = Field(default_factory=PimsSettings)
    web: WebSettings = Field(default_factory=WebSettings)
    alerts: AlertSettings = Field(default_factory=AlertSettings)
    callpop: CallPopSettings = Field(default_factory=CallPopSettings)
    calllog: CallLogSettings = Field(default_factory=CallLogSettings)
    review: ReviewSettings = Field(default_factory=ReviewSettings)
    reports: ReportSettings = Field(default_factory=ReportSettings)
    script: str = "config/script.yaml"
    call_log_dir: str = "logs/calls"
    live_status_file: str = "logs/live_calls.json"  # the agent's current calls, for the portal's Live page
    keep_call_records_days: int = 0  # 0 = keep forever; otherwise records and audio older than this are deleted
    prune_at: str = Field("03:00", pattern=r"^([01]?\d|2[0-3]):[0-5]\d$")  # clinic time (HH:MM): the portal deletes old records then, daily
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
