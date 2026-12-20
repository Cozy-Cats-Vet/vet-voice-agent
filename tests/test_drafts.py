"""Calls staff mark as wrong: the portal form, and scenario drafts with personal details removed."""

from __future__ import annotations

import json
from zoneinfo import ZoneInfo

import pytest
import yaml
from starlette.testclient import TestClient

from vetagent.consistency import Scenario
from vetagent.drafts import draft, redact, scenario_time, write_drafts
from vetagent.web.app import create_app

from .test_web import TZ, write_log

NAMES = {"Jennifer": "Dana", "Whitfield": "Morales", "Tiger": "Biscuit"}


@pytest.mark.parametrize("said,want", [
    ("my card is 4111 1111 1111 1111", "my card is [card number removed]"),
    ("it's four one one one, one one one one, one one one one, one one one one", "it's [card number removed]"),
    ("call me at 301-555-0177", "call me at 410-555-0142"),
    ("call me at three oh one, five five five, zero one seven seven", "call me at 410-555-0142"),
    ("expires 04/28 and the code is 123", "expires [date removed] and the code is 123"),
    ("email jen.w@example.com please", "email [email removed] please"),
    ("Tiger threw up 3 times in 2 days", "Biscuit threw up 3 times in 2 days"),
    ("This is Jennifer Whitfield, about one of my cats", "This is Dana Morales, about one of my cats"),
])
def test_redact(said, want):
    assert redact(said, NAMES) == want


def test_scenario_time_keeps_weekday_and_clinic_time():
    # Tue Mar 3 2026 15:30 UTC = 10:30 AM Eastern -> Tuesday of the scenario week
    assert scenario_time("2026-03-03T15:30:00+00:00", ZoneInfo("America/New_York")) == "2026-12-15T10:30"


def corrected_record(**extra):
    rec = {
        "started_at": "2026-03-03T15:30:00+00:00", "urgency": "routine",
        "client": {"id": "C9", "name": "Jennifer Whitfield"}, "pets": [{"id": "P9", "name": "Tiger"}],
        "transcript_lines": [
            {"speaker": "agent", "text": "Thanks for calling. Am I speaking with Jennifer?"},
            {"speaker": "caller", "text": "Yes. Tiger hasn't eaten in two days."},
            {"speaker": "caller", "text": "My card is 4111 1111 1111 1111 if you need it."},
        ],
        "correction": {"urgency": "same_day", "note": "Tiger should have been transferred, not booked."},
    }
    rec.update(extra)
    return rec


def test_draft_is_a_valid_scenario_without_personal_details():
    d = draft(corrected_record(), ZoneInfo("America/New_York"), "20260303T153000_3015550177_ab12cd")
    text = json.dumps(d)
    for secret in ("Jennifer", "Whitfield", "Tiger", "4111", "3015550177"):
        assert secret not in text
    assert d["turns"] == ["Yes. Biscuit hasn't eaten in two days.", "My card is [card number removed] if you need it."]
    assert d["caller"] == "4105550142" and d["at"] == "2026-12-15T10:30" and d["expect"] == {"urgency": "same_day"}
    Scenario.model_validate(d)


def test_write_drafts_only_for_marked_calls(tmp_path):
    folder = tmp_path / "calls"
    folder.mkdir()
    (folder / "a.json").write_text(json.dumps(corrected_record()))
    (folder / "b.json").write_text(json.dumps({**corrected_record(), "correction": None}))
    path, n = write_drafts(folder, tmp_path / "drafts", ZoneInfo("America/New_York"))
    assert n == 1 and path.parent == tmp_path / "drafts"
    text = path.read_text()
    assert text.startswith("# Scenario drafts") and "Never commit this file" in text
    assert len(yaml.safe_load(text)["scenarios"]) == 1
    assert write_drafts(tmp_path / "empty", tmp_path / "drafts", ZoneInfo("America/New_York")) == (None, 0)


@pytest.fixture
def web(settings, tmp_path):
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    folder = settings.resolve(settings.call_log_dir)
    write_log(folder, "20261217T150405_4105550142", summary="Booked a sick cat")
    return TestClient(create_app(settings, TZ)), folder / "20261217T150405_4105550142.json"


def test_mark_and_unmark_a_call(web):
    client, path = web
    page = client.get("/calls/20261217T150405_4105550142").text
    assert "Mark as handled wrong" in page
    r = client.post("/calls/20261217T150405_4105550142/correction",
                    data={"urgency": "same_day", "note": "should have transferred"}, follow_redirects=False)
    assert r.status_code == 303
    corr = json.loads(path.read_text())["correction"]
    assert corr["urgency"] == "same_day" and corr["note"] == "should have transferred"
    assert "Marked as handled wrong" in client.get("/calls/20261217T150405_4105550142").text
    client.post("/calls/20261217T150405_4105550142/correction", data={"clear": "1"})
    assert "correction" not in json.loads(path.read_text())


def test_correction_refuses_bad_input_and_cross_site(web):
    client, path = web
    url = "/calls/20261217T150405_4105550142/correction"
    assert client.post(url, data={"urgency": "whenever"}).status_code == 400
    assert client.post(url, data={}).status_code == 400
    assert client.post(url, data={"note": "x"}, headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.post("/calls/nope/correction", data={"note": "x"}).status_code == 404
    assert "correction" not in json.loads(path.read_text())
