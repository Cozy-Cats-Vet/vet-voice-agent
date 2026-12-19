"""Who is calling: caller ID from the SIP headers the PBX sends.

A PBX can put the caller's identity in three places. In order of trust:
- P-Asserted-Identity (RFC 3325): the PBX's own statement of who the caller is.
- Remote-Party-ID (older draft, still sent by many PBXes, Grandstream included).
- From: what the calling device put there. On a call transferred inside the PBX
  this is often the original caller, but after an attended transfer it can be
  the staff extension that set up the transfer.

After an attended transfer the PBX tells us about the new party with a re-INVITE
or UPDATE carrying fresh P-Asserted-Identity / Remote-Party-ID headers
("connected line update"), so the same parser is used on those requests.

This module has no pjsua2 dependency so the session and tests can use it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SOURCES = ("p-asserted-identity", "remote-party-id", "from")
_COMPACT = {"f": "from"}
_URI_RE = re.compile(r"<?\s*((?:sips?|tel):[^>,;\s]+(?:;[^>,\s]*)?)\s*>?", re.I)
_NAME_RE = re.compile(r'^\s*(?:"((?:[^"\\]|\\.)*)"|([^<"]*?))\s*<')
_ANONYMOUS = {"anonymous", "restricted", "unknown", "unavailable", "private", ""}


@dataclass
class CallerId:
    number: str = ""  # digits only ("" when withheld or missing)
    name: str = ""
    source: str = "none"  # which header the number came from
    internal: bool = False  # a short internal extension, not a real phone number
    headers: dict[str, str] = field(default_factory=dict)  # raw identity headers, for the call log

    @property
    def external(self) -> bool:
        return bool(self.number) and not self.internal

    def describe(self) -> str:
        if not self.number:
            return "withheld or unknown"
        kind = "internal extension" if self.internal else "phone number"
        name = f' "{self.name}"' if self.name else ""
        where = {"p-asserted-identity": "P-Asserted-Identity", "remote-party-id": "Remote-Party-ID",
                 "from": "From header"}.get(self.source, self.source)
        return f"{self.number}{name} ({kind}, from {where})"

    def as_dict(self) -> dict:
        return {"number": self.number, "name": self.name, "source": self.source,
                "internal": self.internal, "headers": self.headers}


def sip_headers(message: str) -> dict[str, list[str]]:
    """Header name (lower case, compact forms expanded) -> values, from a raw SIP message."""
    head = re.split(r"\r?\n\r?\n", message or "", maxsplit=1)[0]
    lines = re.split(r"\r?\n", head)[1:]  # skip the request/status line
    out: dict[str, list[str]] = {}
    last = None
    for line in lines:
        if line[:1] in (" ", "\t") and last:  # folded continuation
            out[last][-1] += " " + line.strip()
            continue
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        name = name.strip().lower()
        name = _COMPACT.get(name, name)
        out.setdefault(name, []).append(value.strip())
        last = name
    return out


def request_method(message: str) -> str:
    first = (message or "").lstrip().split("\n", 1)[0]
    return "" if first.upper().startswith("SIP/") else first.split(" ", 1)[0].upper()


def _split_values(values: list[str]) -> list[str]:
    """P-Asserted-Identity may hold several comma-separated identities (sip: and tel:)."""
    parts: list[str] = []
    for v in values:
        buf, quoted, angle = "", False, False
        for ch in v:
            if ch == '"':
                quoted = not quoted
            elif ch == "<" and not quoted:
                angle = True
            elif ch == ">" and not quoted:
                angle = False
            if ch == "," and not quoted and not angle:
                parts.append(buf.strip())
                buf = ""
            else:
                buf += ch
        if buf.strip():
            parts.append(buf.strip())
    return parts


def parse_identity(value: str) -> tuple[str, str]:
    """'"Dana Morales" <sip:+14105550142@pbx;user=phone>;party=calling' -> ('14105550142', 'Dana Morales')."""
    name = ""
    m = _NAME_RE.match(value)
    if m:
        name = (m.group(1) if m.group(1) is not None else m.group(2) or "").replace('\\"', '"').strip()
    u = _URI_RE.search(value)
    if not u:
        return "", name
    uri = u.group(1)
    if uri.lower().startswith("tel:"):
        user = uri[4:].split(";", 1)[0]
    else:
        user = uri.split(":", 1)[1].split("@", 1)[0].split(";", 1)[0] if "@" in uri else ""
    # The display name is whatever the sender put there, and it reaches the model: keep it short and plain.
    name = re.sub(r"[^\w .,'&-]", "", name)[:40].strip()
    if name.lower() in _ANONYMOUS:
        name = ""
    if user.strip().lower() in _ANONYMOUS:
        return "", name
    digits = re.sub(r"\D", "", user)
    return digits, name


def caller_id_from_message(message: str, min_external_digits: int = 10) -> CallerId:
    """Pick the most trustworthy identity in an INVITE (or a mid-call re-INVITE/UPDATE)."""
    hdrs = sip_headers(message)
    raw = {name: ", ".join(hdrs[name]) for name in SOURCES if name in hdrs}
    privacy = hdrs.get("privacy")
    if privacy:
        raw["privacy"] = ", ".join(privacy)
    name_fallback = ""
    for source in SOURCES:
        if source not in hdrs:
            continue
        candidates = [parse_identity(v) for v in _split_values(hdrs[source])]
        # Prefer the identity with the most digits (a tel: URI over a short sip: alias).
        candidates.sort(key=lambda c: len(c[0]), reverse=True)
        for number, name in candidates:
            name_fallback = name_fallback or name
            if number:
                return CallerId(number=number, name=name or name_fallback, source=source,
                                internal=is_internal(number, min_external_digits), headers=raw)
    return CallerId(name=name_fallback, headers=raw)


def caller_id_from_number(number: str, min_external_digits: int = 10, source: str = "given") -> CallerId:
    digits = re.sub(r"\D", "", number or "")
    return CallerId(number=digits, source=source if digits else "none",
                    internal=is_internal(digits, min_external_digits))


def is_internal(number: str, min_external_digits: int = 10) -> bool:
    """Short numbers are PBX extensions (front desk, IVR, ring groups), not a caller's phone."""
    return bool(number) and len(number) < min_external_digits


def identity_changed(old: CallerId, new: CallerId) -> bool:
    if not new.number:
        return False  # an update without a number tells us nothing
    return new.number[-10:] != old.number[-10:]
