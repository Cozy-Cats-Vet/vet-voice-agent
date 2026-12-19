"""Alerts to Google Chat when an urgent message comes in (or a call had emergency signs).

Two routes: one for calls that start while the clinic is open, one for calls while it's closed, each with
its own space and rules. Each uses a Google Chat incoming webhook (in the space: Apps & integrations >
Webhooks > Add webhook), kept in .env. A webhook URL carries its own key and token, so treat it as a secret:
anyone who has it can post in the space. It is never logged.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from .config import AlertSettings, ChatAlertRoute
from .script import Script

log = logging.getLogger(__name__)

URGENCY_LABEL = {"emergency": "Emergency", "same_day": "Same day", "routine": "Routine"}
URGENCY_ICON = {"emergency": "\U0001F534", "same_day": "\U0001F7E0", "routine": "\u26AA"}
KIND_LABEL = {"message": "message", "appointment": "appointment request", "booking": "time request",
              "unfinished": "call that ended early"}
MAX_TEXT = 600


def _clean(text: str, limit: int = MAX_TEXT) -> str:
    """Caller-supplied text: no Chat link or mention syntax, no runaway length."""
    text = re.sub(r"\s+", " ", str(text or "")).strip().replace("<", "\u2039").replace(">", "\u203A")
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def _phone(n: str) -> str:
    d = re.sub(r"\D", "", n or "")[-10:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else (n or "unknown")


def _item_title(r: dict) -> str:
    if r.get("type") == "appointment":
        return f"{(r.get('visit_type') or 'Visit').capitalize()}" + (f" for {r['patient_name']}" if r.get("patient_name") else "")
    if r.get("type") == "booking":
        return f"{r.get('visit_type') or 'Visit'} for {r.get('patient_name') or 'a pet'}"
    return r.get("topic") or "Message"


class GoogleChatAlerts:
    def __init__(self, settings: AlertSettings, script: Script, public_url: str = "",
                 client: httpx.AsyncClient | None = None):
        self.s = settings
        self.script = script
        self.public_url = public_url.rstrip("/")
        self._client = client

    @property
    def enabled(self) -> bool:
        return bool(self.s.open_hours.google_chat_webhook_url or self.s.after_hours.google_chat_webhook_url)

    def route(self, clinic_open: bool) -> ChatAlertRoute:
        return self.s.open_hours if clinic_open else self.s.after_hours

    # ---- deciding -----------------------------------------------------------

    def alerts_for(self, log_payload: dict, stem: str, clinic_open: bool) -> list[str]:
        """The Chat messages one finished call should produce (possibly none)."""
        s = self.route(clinic_open)
        if not s.google_chat_webhook_url:
            return []
        out = []
        for i, r in enumerate(log_payload.get("requests") or []):
            urgency = r.get("urgency") or log_payload.get("urgency") or "routine"
            if r.get("type") in s.kinds and urgency in s.urgencies:
                out.append(self._item_text(s, log_payload, stem, i, r, urgency, clinic_open))
        if s.emergency_calls and log_payload.get("red_flags") and not out:
            out.append(self._emergency_text(s, log_payload, stem, clinic_open))
        return out

    def _when(self, payload: dict, clinic_open: bool) -> str:
        try:
            started = datetime.fromisoformat(payload["started_at"]).astimezone(self.script.now().tzinfo)
            at = started.strftime("%a %b %-d, %-I:%M %p")
        except (KeyError, ValueError):
            at = ""
        return f"{at} ({'clinic open' if clinic_open else 'clinic closed'})".strip()

    def _who(self, payload: dict, number: str) -> str:
        client = (payload.get("client") or {}).get("name")
        how = (payload.get("client") or {}).get("identified_by")
        who = f"{_clean(client, 80)}" + (f" (matched by {how})" if how else "") if client else ""
        return (f"{who} \u00B7 " if who else "") + f"call back {_phone(number)}"

    def _link(self, route: ChatAlertRoute, stem: str, item_id: str = "") -> str:
        if not self.public_url:
            return ""
        if not route.include_details:
            # Call pages are named after the caller's number; keep it out of a details-free alert.
            return f"<{self.public_url}/messages|Open the messages inbox>"
        url = f"{self.public_url}/calls/{stem}" + (f"#m-{item_id}" if item_id else "")
        return f"<{url}|Open in the call records>"

    def _item_text(self, route: ChatAlertRoute, p: dict, stem: str, index: int, r: dict, urgency: str, clinic_open: bool) -> str:
        kind = r.get("type", "message")
        label = "voice message" if kind == "message" and r.get("verbatim") is not None else KIND_LABEL.get(kind, kind)
        box = self.script.messages.mailbox_name(r.get("mailbox") or self.script.messages.default_id())
        lines = [f"{URGENCY_ICON.get(urgency, '')} *{URGENCY_LABEL.get(urgency, urgency)} {label}* \u00B7 {box}"]
        if route.include_details:
            lines.append(f"*{_clean(_item_title(r), 120)}*")
            number = r.get("callback_number") or p.get("caller_number") or ""
            confirmed = " (confirmed)" if r.get("callback_confirmed") else ""
            lines.append(self._who(p, number) + confirmed)
            text = r.get("message") or r.get("notes") or r.get("chief_complaint") or ""
            if text:
                lines.append(_clean(text))
            if r.get("verbatim"):
                lines.append(f"_In their words:_ \u201C{_clean(r['verbatim'])}\u201D")
            if r.get("audio"):
                lines.append("Recording available on the call page.")
            if r.get("saved_on_hangup"):
                lines.append("_The caller hung up while leaving this message._")
        lines.append(self._when(p, clinic_open))
        link = self._link(route, stem, f"{stem}-{index}")
        if link:
            lines.append(link)
        return "\n".join(line for line in lines if line)

    def _emergency_text(self, route: ChatAlertRoute, p: dict, stem: str, clinic_open: bool) -> str:
        flags = ", ".join(sorted(set(p.get("red_flags") or [])))
        lines = [f"{URGENCY_ICON['emergency']} *Emergency call* \u00B7 {flags}"]
        if route.include_details:
            lines.append(self._who(p, p.get("caller_number") or ""))
            if p.get("summary"):
                lines.append(_clean(p["summary"]))
        lines.append(f"Outcome: {_clean(p.get('outcome') or 'unknown', 200)}")
        lines.append(self._when(p, clinic_open))
        link = self._link(route, stem)
        if link:
            lines.append(link)
        return "\n".join(line for line in lines if line)

    # ---- sending ------------------------------------------------------------------

    def _url_and_body(self, url: str, text: str, thread_key: str) -> tuple[str, dict]:
        body: dict = {"text": text}
        if thread_key:
            parts = urlsplit(url)
            query = dict(parse_qsl(parts.query))
            query["messageReplyOption"] = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
            url = urlunsplit(parts._replace(query=urlencode(query)))
            body["thread"] = {"threadKey": thread_key}
        return url, body

    def thread_key(self) -> str:
        if self.s.thread == "day":
            return "vetagent-" + self.script.now().strftime("%Y-%m-%d")
        return ""

    async def send(self, route: ChatAlertRoute, text: str) -> tuple[bool, str]:
        """Post one message to a route's space. Returns (sent, error). Never raises."""
        if not route.google_chat_webhook_url:
            return False, "no webhook set for this route"
        url, body = self._url_and_body(route.google_chat_webhook_url, text, self.thread_key())
        client = self._client or httpx.AsyncClient(timeout=self.s.timeout_s)
        error = ""
        try:
            for attempt in range(3):
                try:
                    resp = await client.post(url, json=body)
                except httpx.HTTPError as exc:
                    error = f"{type(exc).__name__}"
                else:
                    if resp.status_code < 300:
                        return True, ""
                    error = f"HTTP {resp.status_code}"
                    if resp.status_code < 500 and resp.status_code != 429:
                        break  # a bad URL or a removed webhook won't fix itself
                await asyncio.sleep(self.s.retry_delay_s * (attempt + 1))
        finally:
            if self._client is None:
                await client.aclose()
        host = urlsplit(url).hostname  # never log the URL itself: it holds the key and token
        log.error("Google Chat alert to %s failed: %s", host, error)
        return False, error

    async def call_finished(self, log_payload: dict, stem: str, clinic_open: bool) -> list[dict]:
        """Send the alerts for a finished call. Returns what happened, for the call log."""
        if not self.enabled:
            return []
        route_name = "open_hours" if clinic_open else "after_hours"
        results = []
        for text in self.alerts_for(log_payload, stem, clinic_open):
            sent, error = await self.send(self.route(clinic_open), text)
            results.append({"to": f"google_chat:{route_name}", "sent": sent, **({"error": error} if error else {})})
        return results
