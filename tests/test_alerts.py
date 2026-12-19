"""Google Chat alerts: office-hours and after-hours routes, what's included, retries, and the call hook.
No real requests: a fake transport stands in for Google Chat."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import httpx
import pytest

from vetagent.alerts import GoogleChatAlerts
from vetagent.config import AlertSettings, ChatAlertRoute

from .conftest import message, text_block, tool_block
from .test_session import finished, make_session, say

OPEN_URL = "https://chat.googleapis.com/v1/spaces/OPEN/messages?key=k1&token=t1"
CLOSED_URL = "https://chat.googleapis.com/v1/spaces/ONCALL/messages?key=k2&token=t2"
STEM = "20261218T034500_4435550123"


class FakeChat:
    def __init__(self, statuses=(200,)):
        self.statuses = list(statuses)
        self.posts: list[tuple[httpx.URL, dict]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.posts.append((request.url, json.loads(request.content)))
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return httpx.Response(status, json={})

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def settings(**after):
    return AlertSettings(open_hours=ChatAlertRoute(google_chat_webhook_url=OPEN_URL),
                         after_hours=ChatAlertRoute(google_chat_webhook_url=CLOSED_URL, **after), retry_delay_s=0)


def payload(**extra):
    p = {"started_at": "2026-12-18T03:45:00+00:00", "caller_number": "4435550123", "urgency": "same_day",
         "client": {"id": "C2", "name": "Priya Shah"}, "red_flags": [], "summary": "s", "outcome": "message taken",
         "requests": [{"type": "message", "topic": "Cat vomiting since this evening", "mailbox": "front_desk",
                       "urgency": "same_day", "message": "Pepper vomited four times <users/all>",
                       "verbatim": "she keeps throwing up", "audio": f"{STEM}_msg1.wav",
                       "callback_number": "4435550123", "callback_confirmed": True}]}
    p.update(extra)
    return p


async def test_routes_by_clinic_hours(script):
    chat = FakeChat()
    alerts = GoogleChatAlerts(settings(), script, "https://calls.clinic.example", client=chat.client())
    after = await alerts.call_finished(payload(), STEM, clinic_open=False)
    during = await alerts.call_finished(payload(), STEM, clinic_open=True)
    assert after == [{"to": "google_chat:after_hours", "sent": True}]
    assert during == [{"to": "google_chat:open_hours", "sent": True}]
    assert [u.path for u, _ in chat.posts] == ["/v1/spaces/ONCALL/messages", "/v1/spaces/OPEN/messages"]
    url, body = chat.posts[0]
    assert url.params["key"] == "k2" and url.params["token"] == "t2"
    assert url.params["messageReplyOption"] == "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
    assert body["thread"]["threadKey"].startswith("vetagent-")
    text = body["text"]
    assert text.startswith("\U0001F7E0 *Same day voice message* \u00B7 Front desk")
    assert "*Cat vomiting since this evening*" in text and "Priya Shah \u00B7 call back (443) 555-0123 (confirmed)" in text
    assert "\u201Cshe keeps throwing up\u201D" in text and "Recording available" in text
    assert "<users/all>" not in text and "\u2039users/all\u203A" in text  # caller words can't mention or link
    assert f"<https://calls.clinic.example/calls/{STEM}#m-{STEM}-0|Open in the call records>" in text
    assert "(clinic closed)" in text


async def test_route_rules_are_separate(script):
    s = settings(urgencies=["emergency"])  # after hours: emergencies only
    alerts = GoogleChatAlerts(s, script)
    assert alerts.alerts_for(payload(), STEM, clinic_open=False) == []
    assert len(alerts.alerts_for(payload(), STEM, clinic_open=True)) == 1
    s.open_hours.google_chat_webhook_url = ""  # office-hours route off
    assert alerts.alerts_for(payload(), STEM, clinic_open=True) == []
    routine = payload(requests=[{"type": "message", "topic": "t", "message": "m", "urgency": "routine"}], urgency="routine")
    assert alerts.alerts_for(routine, STEM, clinic_open=False) == []
    s.after_hours.kinds = ["appointment"]
    s.after_hours.urgencies = ["same_day"]
    assert alerts.alerts_for(payload(), STEM, clinic_open=False) == []


async def test_minimal_details(script):
    alerts = GoogleChatAlerts(settings(include_details=False), script, "https://calls.clinic.example")
    [text] = alerts.alerts_for(payload(), STEM, clinic_open=False)
    assert "Priya" not in text and "555" not in text and "vomiting" not in text.lower()
    assert "Same day voice message" in text and "<https://calls.clinic.example/messages|Open the messages inbox>" in text


async def test_emergency_call_alert(script):
    alerts = GoogleChatAlerts(settings(), script)
    p = payload(requests=[], red_flags=["toxin", "toxin"], urgency="emergency",
                summary="Cat chewed a lily; referred to the ER.", outcome="referred to emergency hospital")
    [text] = alerts.alerts_for(p, STEM, clinic_open=False)
    assert text.startswith("\U0001F534 *Emergency call* \u00B7 toxin")
    assert "Outcome: referred to emergency hospital" in text and "lily" in text
    alerts.s.after_hours.emergency_calls = False
    assert alerts.alerts_for(p, STEM, clinic_open=False) == []


async def test_retries_then_gives_up_quietly(script, caplog):
    chat = FakeChat([503, 200])
    alerts = GoogleChatAlerts(settings(), script, client=chat.client())
    assert await alerts.send(alerts.route(False), "hi") == (True, "")
    assert len(chat.posts) == 2

    chat = FakeChat([404])
    alerts = GoogleChatAlerts(settings(), script, client=chat.client())
    assert await alerts.send(alerts.route(False), "hi") == (False, "HTTP 404")
    assert len(chat.posts) == 1  # a removed webhook isn't retried
    assert "token" not in caplog.text and "k2" not in caplog.text  # the secret URL is never logged


async def test_no_thread_option(script):
    chat = FakeChat()
    s = settings()
    s.thread = "none"
    await GoogleChatAlerts(s, script, client=chat.client()).send(s.after_hours, "hi")
    url, body = chat.posts[0]
    assert "thread" not in body and "messageReplyOption" not in str(url)


async def test_finished_call_sends_alert_and_logs_it(settings_fixture, script, pims, fake_claude_factory, monkeypatch):
    settings_ = settings_fixture
    settings_.alerts = settings()
    monkeypatch.setattr(type(script), "is_open", lambda self, at=None: False)
    script.keypad.confirm_callback = False
    claude = fake_claude_factory([message(
        text_block("I've passed your message to our team."),
        tool_block("take_message", {"topic": "Vomiting", "mailbox": "medical", "message": "Vomiting since 7pm",
                                    "urgency": "same_day"}))])
    session, stt, tts, control = make_session(settings_, script, pims, claude)
    chat = FakeChat()
    session.alerts._client = chat.client()
    await session.start()
    await say(stt, "My cat has been throwing up since seven")
    await session.caller_hung_up()
    await finished(session)
    assert [u.path for u, _ in chat.posts] == ["/v1/spaces/ONCALL/messages"]
    assert "Medical team" in chat.posts[0][1]["text"]
    [log_file] = (settings_.base_dir / settings_.call_log_dir).glob("*.json")
    assert json.loads(log_file.read_text())["alerts"] == [{"to": "google_chat:after_hours", "sent": True}]


async def test_no_webhooks_no_requests(settings_fixture, script, pims, fake_claude_factory):
    claude = fake_claude_factory([message(text_block("Hi."))])
    session, stt, tts, control = make_session(settings_fixture, script, pims, claude)
    assert not session.alerts.enabled
    await session.start()
    await say(stt, "Hello I need to leave an urgent message please")
    await session.caller_hung_up()
    await finished(session)
    [log_file] = (settings_fixture.base_dir / settings_fixture.call_log_dir).glob("*.json")
    assert "alerts" not in json.loads(log_file.read_text())


@pytest.fixture
def settings_fixture(settings):
    return settings
