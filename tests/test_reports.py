"""Reports page: numbers from call records, cost estimate, charts and the page itself."""

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from starlette.testclient import TestClient

from vetagent.config import ReportSettings
from vetagent.web import reports
from vetagent.web.app import create_app
from vetagent.web.store import CallStore

TZ = ZoneInfo("America/New_York")


def write(folder, when: datetime, **data):
    folder.mkdir(parents=True, exist_ok=True)
    stem = when.astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%S") + "_4105550142_ab12cd"
    base = {"started_at": when.isoformat(), "ended_at": (when + timedelta(seconds=90)).isoformat(),
            "duration_s": 90, "caller_number": "4105550142", "urgency": "routine", "reason": "appointment",
            "outcome": "completed", "summary": "", "requests": [], "actions": [], "transcript_lines": []}
    base.update(data)
    (folder / f"{stem}.json").write_text(json.dumps(base))


def sample(folder):
    write(folder, datetime(2026, 12, 14, 9, 5, tzinfo=TZ),
          requests=[{"type": "appointment"}], llm_usage=[{"model": "claude-sonnet-5-5", "input": 1000, "output": 1000,
                                                         "cache_read": 100000, "cache_write": 0}],
          transcript_lines=[{"speaker": "agent", "text": "x" * 1000}, {"speaker": "caller", "text": "y" * 500}])
    write(folder, datetime(2026, 12, 14, 12, 30, tzinfo=TZ), outcome="transferred to staff: same day",
          urgency="same_day", reason="sick_or_injured",
          actions=[{"kind": "transfer", "ok": False}, {"kind": "transfer", "ok": True}])
    write(folder, datetime(2026, 12, 15, 19, 0, tzinfo=TZ), outcome="caller hung up", urgency="emergency",
          reason="sick_or_injured", red_flags=["seizure"], correction={"urgency": "emergency"})
    write(folder, datetime(2026, 11, 1, 10, 0, tzinfo=TZ))  # outside the range


def test_report_numbers(tmp_path):
    sample(tmp_path)
    recs = CallStore(tmp_path, TZ).all()
    state = lambda at: "lunch" if at.hour == 12 else ("open" if 8 <= at.hour < 17 else "closed")
    rep = reports.build(recs, date(2026, 12, 14), date(2026, 12, 20), ReportSettings(), state)
    assert rep.calls == 3 and round(rep.minutes, 1) == 4.5
    assert rep.outcomes == {"completed": 1, "transferred": 1, "hung up": 1}
    assert rep.flows["sick_or_injured"] == 2 and rep.urgency["emergency"] == 1 and rep.emergency_calls == 1
    assert rep.requests == {"appointment": 1} and rep.corrections == 1
    assert (rep.transfer_tries, rep.transfer_answered, rep.answer_rate) == (2, 1, 0.5)
    assert rep.when == {"open": 1, "lunch": 1, "closed": 1}
    assert len(rep.per_day) == 7 and sum(rep.per_day[date(2026, 12, 14)].values()) == 2
    assert rep.per_hour[9] == 1 and rep.per_hour[19] == 1
    # Claude: 1000 in x $2 + 1000 out x $10 + 100k cached x $0.10, per million = $0.022
    assert abs(rep.cost_llm - 0.022) < 1e-9
    # Deepgram: 4.5 min x $0.0061 + 1000 agent characters x $0.030 per 1000
    assert abs(rep.cost_speech - (4.5 * 0.0061 + 0.030)) < 1e-9
    assert rep.pct(1) == "33%"


def test_charts_render_with_hover_text(tmp_path):
    sample(tmp_path)
    rep = reports.build(CallStore(tmp_path, TZ).all(), date(2026, 12, 14), date(2026, 12, 20), ReportSettings())
    day = reports.calls_per_day_svg(rep)
    assert day.startswith("<svg") and "Mon Dec 14: 2 calls" in day and "Transferred to staff: 1" in day
    hour = reports.calls_by_hour_svg(rep)
    assert "9 AM: 1 call<" in hour and "7 PM: 1 call<" in hour
    empty = reports.build([], date(2026, 12, 14), date(2026, 12, 14), ReportSettings())
    assert reports.calls_per_day_svg(empty).startswith("<svg") and empty.answer_rate is None


def test_reports_page(settings, tmp_path):
    settings.web.inbox_db = str(tmp_path / "inbox.sqlite")
    sample(settings.resolve(settings.call_log_dir))
    client = TestClient(create_app(settings, TZ))
    page = client.get("/reports?from=2026-12-14&to=2026-12-20")
    assert page.status_code == 200
    assert 'href="/reports"' in page.text and "Agent calls per day" in page.text and "<svg" in page.text
    assert "of transfer tries answered (1 of 2)" in page.text and "Sick or injured" in page.text
    assert "script-src 'none'" in page.headers["content-security-policy"]
    assert client.get("/reports?from=junk&to=2026-12-20").status_code == 200  # bad dates fall back
    assert "All phone calls" not in page.text and "staff-call transcription is on" in page.text


def staff(when: datetime, direction: str, secs: float, data=None, agent_call=None):
    from vetagent.web.staffcalls import StaffCall

    leg = {"call_started_at": when.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ"), "first_seen_at": "",
           "duration_seconds": secs, "call_direction": direction, "extension": "101", "state": "done",
           "remote_number": None if direction == "internal_transfer" else "+14105550142"}
    return StaffCall(f"k{when:%d%H%M}", [leg], data, TZ, agent_call=agent_call)


def test_staff_and_outgoing_calls(tmp_path):
    sample(tmp_path)
    recs = CallStore(tmp_path, TZ).all()
    transferred = next(r for r in recs if r.outcome_kind == "transferred")
    rep = reports.build(recs, date(2026, 12, 14), date(2026, 12, 20), ReportSettings())
    calls = [staff(datetime(2026, 12, 14, 12, 31, tzinfo=TZ), "inbound", 120, {"outcome": "refill"}, transferred),
             staff(datetime(2026, 12, 15, 10, 0, tzinfo=TZ), "inbound", 60,
                   {"outcome": "appointment_booked", "follow_up_needed": True, "red_flags": ["seizure"]}),
             staff(datetime(2026, 12, 15, 14, 0, tzinfo=TZ), "outbound", 180, {"outcome": "results_given"}),
             staff(datetime(2026, 12, 16, 9, 0, tzinfo=TZ), "outbound", 30),  # not summarized yet
             staff(datetime(2026, 12, 16, 9, 30, tzinfo=TZ), "internal_transfer", 30),  # desk to desk: left out
             staff(datetime(2026, 11, 2, 9, 0, tzinfo=TZ), "inbound", 30)]  # outside the range
    st = reports.add_staff(rep, calls).staff
    assert (st.answered, st.outbound, st.from_agent, st.calls) == (2, 2, 1, 4)
    assert (st.answered_minutes, st.outbound_minutes) == (3.0, 3.5)
    assert st.incoming(rep.calls) == 4 and st.agent_only(rep.calls) == 2  # the transfer counts once, as staff
    assert (st.follow_ups, st.emergency_words) == (1, 1)
    assert st.outcomes == {"refill": 1, "appointment_booked": 1, "results_given": 1, "": 1}
    assert reports.staff_outcome_name("") == "Not summarized yet"
    assert st.per_day[date(2026, 12, 14)] == {"agent": 1, "staff": 1}
    assert st.per_day[date(2026, 12, 15)] == {"agent": 1, "staff": 1, "outbound": 1}
    svg = reports.all_calls_per_day_svg(rep)
    assert "Mon Dec 14: 2 calls\nAI agent only: 1\nAnswered by staff: 1" in svg and "Outgoing by staff: 1" in svg
