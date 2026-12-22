"""What the front desk learns about a caller being handed over (attended transfer): the name and number their phone
shows while it rings, and the one line the agent says when they answer. Pure functions, testable without pjsua2."""

from __future__ import annotations

URGENCY_WORDS = {"emergency": "emergency", "same_day": "same day"}


def identity_header(display: str, number: str, domain: str) -> str:
    """P-Asserted-Identity value for the ringing call. Quotes, backslashes and line breaks are dropped from the
    display name and only digits (and +) kept in the number, since both come from the call."""
    name = "".join(ch for ch in display if ch not in '"\\\r\n').strip()[:60]
    user = "".join(ch for ch in number if ch.isdigit() or ch == "+") or "anonymous"
    return (f'"{name}" ' if name else "") + f"<sip:{user}@{domain}>"


def desk_display(agent_name: str, client_name: str, caller_number: str, urgency: str) -> str:
    """Shown on the desk phone while it rings, e.g. "<agent name>: Dana Morales, same day"."""
    who = client_name or caller_number or "caller"
    urg = URGENCY_WORDS.get(urgency)
    return f"{agent_name}: {who}" + (f", {urg}" if urg else "")


def introduction(agent_name: str, client_name: str, urgency: str, reason: str) -> str:
    """The line staff hear when they pick up, before the caller is connected."""
    who = client_name or "a caller who isn't on file"
    urg = URGENCY_WORDS.get(urgency)
    reason = " ".join(reason.split())[:140].rstrip(".")
    line = f"Hi, it's {agent_name} with a transfer: {who}"
    if urg:
        line += f", {urg}" if urg != "emergency" else ". This is an emergency"
    if reason:
        line += f". {reason}"
    return line + ". Connecting you now."
