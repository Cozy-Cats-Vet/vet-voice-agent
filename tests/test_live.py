"""Live status file (agent -> portal), the Live page, and the ringback tone for attended transfers."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from vetagent.live import RINGING, LiveCalls, read_status
from vetagent.sip.tones import CYCLE_MS, ringback
from vetagent.web.app import create_app

TZ = ZoneInfo("America/New_York")


def test_live_calls_round_trip(tmp_path):
    path = tmp_path / "live.json"
    live = LiveCalls(path)
    live.registration(True, "200 OK")
    live.add("a", "4105550142")
    live.update("a", status=RINGING, transfer_attempts=1, client_name="Dana Morales")
    live.update("missing", status=RINGING)  # unknown calls are ignored
    data = read_status(path)
    assert data["running"] and data["agent"]["registered"]
    [call] = data["calls"]
    assert call["status"] == RINGING and call["transfer_attempts"] == 1 and call["client_name"] == "Dana Morales"
    assert "transcript" not in json.dumps(data)  # nothing the caller said
    live.remove("a")
    assert read_status(path)["calls"] == []
    assert not (tmp_path / "live.json.tmp").exists()


def test_stale_or_stopped_agent_shows_not_running(tmp_path):
    path = tmp_path / "live.json"
    live = LiveCalls(path)
    live.add("a", "4105550142")
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    stale = read_status(path, now=later)
    assert not stale["running"] and stale["calls"] == []
    live.clear()
    assert not read_status(path)["running"]
    assert not read_status(tmp_path / "missing.json")["running"]


def test_ringback_pattern():
    on = ringback(0, 100)
    off = ringback(2500, 100)
    assert len(on) == len(off) == 1600  # 100 ms at 8 kHz, 16-bit
    assert any(on) and not any(off)  # 2 s of tone, then silence
    assert ringback(CYCLE_MS, 100) == on  # repeats every 6 s
    assert len(ringback(5950, 100)) == 1600  # wraps around the end of the cycle


def test_live_page_and_feed(settings, tmp_path):
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    settings.live_status_file = str(tmp_path / "live.json")
    client = TestClient(create_app(settings, TZ))
    assert client.get("/live.json").json()["running"] is False
    live = LiveCalls(tmp_path / "live.json")
    live.registration(True, "200 OK")
    live.add("a", "4105550142")
    feed = client.get("/live.json").json()
    assert feed["running"] and feed["calls"][0]["caller_number"] == "4105550142"
    page = client.get("/live")
    assert page.status_code == 200 and "live.js" in page.text and 'href="/live"' in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
