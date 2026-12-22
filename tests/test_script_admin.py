"""The web page's Script section: edits are saved only when script.yaml stays valid."""

from __future__ import annotations

import re
import shutil
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

from vetagent import script_edit
from vetagent.script import load_script
from vetagent.web.app import create_app

from .conftest import ROOT

TZ = ZoneInfo("America/New_York")
NAME = load_script(ROOT / "config" / "script.yaml").clinic.agent_name  # so a rename needs no change here


@pytest.fixture
def admin(settings, tmp_path):
    path = tmp_path / "script.yaml"
    shutil.copy(ROOT / "config" / "script.yaml", path)
    settings.script = str(path)
    settings.web.script_history_dir = str(tmp_path / "history")
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    return settings, path, tmp_path / "history"


def client_for(settings):
    return TestClient(create_app(settings, TZ))


def base_of(page: str) -> str:
    return re.search(r'name="base" value="([0-9a-f]+)"', page).group(1)


def test_page_shows_the_live_script(admin):
    settings, path, _ = admin
    c = client_for(settings)
    page = c.get("/admin/script")
    assert page.status_code == 200 and "<textarea" in page.text
    assert "cozycats.vet/emergencies" in page.text  # the file's text, escaped into the editor
    assert "Check before go-live" not in page.text  # no sample values left in the real script
    assert 'href="/admin/script"' in c.get("/").text  # in the top bar


def test_page_flags_sample_values(admin):
    settings, path, _ = admin
    path.write_text(path.read_text().replace('phone: "301-587-0052"', 'phone: "410-555-0100"'))
    assert "Check before go-live" in client_for(settings).get("/admin/script").text


def test_check_does_not_save(admin):
    settings, path, history = admin
    before = path.read_text()
    c = client_for(settings)
    text = before.replace(f'agent_name: "{NAME}"', 'agent_name: "Mia"')
    assert text != before
    r = c.post("/admin/script", data={"text": text, "action": "check", "base": base_of(c.get("/admin/script").text)})
    assert r.status_code == 200 and "Valid." in r.text and 'agent_name: &#34;Mia&#34;' in r.text
    assert path.read_text() == before and not history.exists()


def test_save_keeps_a_copy_and_applies(admin):
    settings, path, history = admin
    before = path.read_text()
    c = client_for(settings)
    text = before.replace(f'agent_name: "{NAME}"', 'agent_name: "Mia"').replace("\n", "\r\n")  # browsers send CRLF
    r = c.post("/admin/script", data={"text": text, "action": "save", "base": base_of(c.get("/admin/script").text)},
               follow_redirects=False)
    assert r.status_code == 303 and "saved=script-" in r.headers["location"]
    assert "\r" not in path.read_text() and load_script(path).clinic.agent_name == "Mia"
    [copy] = script_edit.history(history)
    assert copy.read_text() == before
    assert "-> " in (history / "changes.log").read_text()
    page = c.get(r.headers["location"])
    assert "Saved." in page.text and copy.name in page.text
    assert c.get(f"/admin/script/history/{copy.name}").text == before
    loaded = c.get(f"/admin/script?version={copy.name}")
    assert "isn't live until you save it" in loaded.text and f'agent_name: &#34;{NAME}&#34;' in loaded.text


@pytest.mark.parametrize("make,message", [
    (lambda t: "clinic: [\n", "Not valid YAML. Line"),
    (lambda t: t + "\ngreeting: {}\n", "appears twice"),
    (lambda t: t.replace("say_when_closed:", "say_when_close:", 1), "not a setting the agent knows"),
])
def test_invalid_scripts_are_refused(admin, make, message):
    settings, path, history = admin
    before = path.read_text()
    c = client_for(settings)
    r = c.post("/admin/script", data={"text": make(before), "action": "save",
                                      "base": base_of(c.get("/admin/script").text)})
    assert r.status_code == 400 and message in r.text and "can't be saved yet" in r.text
    assert path.read_text() == before and not history.exists()


@pytest.mark.parametrize("change,message", [
    (lambda t: t.replace("flows:", "flows_removed:", 1), "not a setting the agent knows"),
    (lambda t: re.sub(r'(- id: "breathing"\n\s+patterns:\n\s+- )"', r'\1"(unclosed', t, count=1), "not a valid pattern"),
    (lambda t: t.replace('action_when_closed: "advise"', 'action_when_closed: "maybe"'), "action_when_closed"),
])
def test_model_and_pattern_errors(change, message):
    text = change((ROOT / "config" / "script.yaml").read_text())
    result = script_edit.check(text)
    assert not result.ok and any(message in e for e in result.errors), result.errors


def test_someone_else_saved_first(admin):
    settings, path, _ = admin
    c = client_for(settings)
    stale = base_of(c.get("/admin/script").text)
    path.write_text(path.read_text() + "\n# edited elsewhere\n")
    r = c.post("/admin/script", data={"text": path.read_text().replace(NAME, "Mia"), "action": "save", "base": stale})
    assert r.status_code == 409 and "changed by someone else" in r.text
    assert "Mia" not in path.read_text()


def test_cross_site_and_bad_names_refused(admin):
    settings, path, _ = admin
    c = client_for(settings)
    r = c.post("/admin/script", data={"text": "x", "action": "save", "base": ""},
               headers={"origin": "https://evil.example", "sec-fetch-site": "cross-site"})
    assert r.status_code == 403
    assert c.get("/admin/script/history/..%2Fscript.yaml").status_code == 404
    assert c.get("/admin/script?version=../script.yaml").status_code == 404


def test_editor_can_be_turned_off(admin):
    settings, *_ = admin
    settings.web.script_editor = False
    c = client_for(settings)
    assert c.get("/admin/script").status_code == 404 and "/admin/script" not in c.get("/").text


def test_history_is_trimmed(tmp_path):
    path, history = tmp_path / "script.yaml", tmp_path / "h"
    path.write_text("v0\n")
    for i in range(5):
        script_edit.save(path, f"v{i + 1}\n", history, keep=3)
    assert len(script_edit.history(history)) == 3 and path.read_text() == "v5\n"
