"""Reports page: how the clinic's calls went over a date range.

The agent's calls come from its JSON call records. When staff-call transcription is on (settings `calllog:`),
calls answered by staff and outgoing calls by staff come from its recordings database too, so the page also
shows every phone call the clinic had. Nothing extra is stored: it covers whatever retention keeps.
Charts are drawn here as inline SVG: the portal runs no script on this page, so hover details use SVG <title>
tooltips, and every chart has the same numbers in a table below it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html import escape
from typing import Callable

from ..config import ReportSettings
from .store import CallRecord

# Outcomes, in stacking order (bottom first), with the reference palette's first three categorical slots
# (validated as adjacent pairs; the table view below each chart carries the exact numbers).
OUTCOMES = [("completed", "Handled by the agent", "#257de0"),
            ("transferred", "Transferred to staff", "#f47230"),
            ("hung up", "Caller hung up", "#00b894")]
BAR = "#257de0"
FLOW_NAMES = {"pet_passed": "Cat died / end of life", "sick_or_injured": "Sick or injured", "change_appointment":
              "Cancel or reschedule", "appointment": "Appointment", "refill": "Refill", "general": "General question"}
# Who handled each call, for the all-calls chart. An agent call that was transferred and answered by staff counts
# once, as a staff call. Same three palette slots as OUTCOMES, in the same order (the chart has its own legend).
HANDLED_BY = [("agent", "AI agent only", "#257de0"),
              ("staff", "Answered by staff", "#f47230"),
              ("outbound", "Outgoing by staff", "#00b894")]
STAFF_OUTCOMES = {
    "appointment_booked": "Appointment booked", "appointment_changed": "Appointment changed", "refill": "Refill",
    "medical_advice": "Medical advice", "results_given": "Results given", "billing": "Billing",
    "message_taken": "Message taken", "transferred": "Transferred", "information_only": "Information only",
    "no_conversation": "No conversation", "other": "Other", "": "Not summarized yet"}
REQUEST_NAMES = {"message": "Messages", "appointment": "Appointment requests", "booking": "Times requested",
                 "unfinished": "Calls ended early (saved)"}


@dataclass
class StaffReport:
    """Calls answered or made by staff, from the staff-call recordings, plus how all calls split between the
    agent and staff."""

    answered: int = 0
    outbound: int = 0
    answered_minutes: float = 0.0
    outbound_minutes: float = 0.0
    from_agent: int = 0  # answered calls that the agent transferred
    follow_ups: int = 0
    emergency_words: int = 0
    outcomes: Counter = field(default_factory=Counter)  # summary outcome of every staff call, both directions
    per_day: dict[date, Counter] = field(default_factory=dict)  # keys from HANDLED_BY

    @property
    def calls(self) -> int:
        return self.answered + self.outbound

    def incoming(self, agent_calls: int) -> int:
        return agent_calls - self.from_agent + self.answered

    def agent_only(self, agent_calls: int) -> int:
        return agent_calls - self.from_agent


@dataclass
class Report:
    day_from: date
    day_to: date
    calls: int = 0
    minutes: float = 0.0
    outcomes: Counter = field(default_factory=Counter)
    urgency: Counter = field(default_factory=Counter)
    flows: Counter = field(default_factory=Counter)
    requests: Counter = field(default_factory=Counter)
    when: Counter = field(default_factory=Counter)  # open / lunch / closed
    per_day: dict[date, Counter] = field(default_factory=dict)
    per_hour: Counter = field(default_factory=Counter)
    transfer_tries: int = 0
    transfer_answered: int = 0
    emergency_calls: int = 0
    cost_llm: float = 0.0
    cost_speech: float = 0.0
    corrections: int = 0
    staff: StaffReport | None = None  # None when staff-call transcription is off

    @property
    def avg_minutes(self) -> float:
        return self.minutes / self.calls if self.calls else 0.0

    @property
    def cost(self) -> float:
        return self.cost_llm + self.cost_speech

    @property
    def answer_rate(self) -> float | None:
        return self.transfer_answered / self.transfer_tries if self.transfer_tries else None

    def pct(self, n: int) -> str:
        return f"{round(100 * n / self.calls)}%" if self.calls else "0%"


def _duration_s(r: CallRecord) -> float:
    secs = r.data.get("duration_s")
    if secs is None:
        try:
            secs = (datetime.fromisoformat(r.data["ended_at"]) - datetime.fromisoformat(r.data["started_at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            secs = 0
    return max(0.0, float(secs or 0))


def llm_cost(usage: list[dict], prices: ReportSettings) -> float:
    total = 0.0
    for u in usage or []:
        p = prices.llm_prices.get(u.get("model", ""), prices.llm_default)
        total += (u.get("input", 0) * p.input + u.get("output", 0) * p.output
                  + u.get("cache_read", 0) * p.cache_read + u.get("cache_write", 0) * p.cache_write) / 1e6
    return total


def speech_cost(r: CallRecord, secs: float, prices: ReportSettings) -> float:
    spoken = sum(len(x.get("text", "")) for x in r.data.get("transcript_lines") or [] if x.get("speaker") == "agent")
    return secs / 60 * prices.stt_per_min + spoken / 1000 * prices.tts_per_1k_chars


def build(records: list[CallRecord], day_from: date, day_to: date, prices: ReportSettings,
          clinic_state: Callable[[datetime], str] | None = None) -> Report:
    """clinic_state(started) -> "open" | "lunch" | "closed", from the script's hours (None: not counted)."""
    rep = Report(day_from, day_to)
    d = day_from
    while d <= day_to:
        rep.per_day[d] = Counter()
        d += timedelta(days=1)
    for r in records:
        started = r.started
        if not day_from <= started.date() <= day_to:
            continue
        secs = _duration_s(r)
        kind = r.outcome_kind if r.outcome_kind in ("completed", "transferred", "hung up") else "completed"
        rep.calls += 1
        rep.minutes += secs / 60
        rep.outcomes[kind] += 1
        rep.urgency[r.urgency] += 1
        rep.flows[r.flow or "unknown"] += 1
        rep.per_day[started.date()][kind] += 1
        rep.per_hour[started.hour] += 1
        if clinic_state:
            rep.when[clinic_state(started)] += 1
        if r.urgency == "emergency" or r.red_flags:
            rep.emergency_calls += 1
        for q in r.data.get("requests") or []:
            rep.requests[q.get("type", "message")] += 1
        for a in r.data.get("actions") or []:
            if a.get("kind") == "transfer":
                rep.transfer_tries += 1
                rep.transfer_answered += bool(a.get("ok"))
        if r.data.get("correction"):
            rep.corrections += 1
        rep.cost_llm += llm_cost(r.data.get("llm_usage") or [], prices)
        rep.cost_speech += speech_cost(r, secs, prices)
    return rep


def _staff_minutes(call) -> float:
    return sum(leg["duration_seconds"] or 0 for leg in call.legs) / 60


def add_staff(rep: Report, staff_calls: list) -> Report:
    """Add staff calls (web.staffcalls.StaffCall) to a report from build(). Calls without a caller number on
    any leg are internal (desk to desk) and left out."""
    st = StaffReport(per_day={d: Counter(agent=sum(c.values())) for d, c in rep.per_day.items()})
    for call in staff_calls:
        started = call.started
        if not rep.day_from <= started.date() <= rep.day_to or call.direction not in ("inbound", "outbound"):
            continue
        data = call.data or {}
        if call.direction == "outbound":
            st.outbound += 1
            st.outbound_minutes += _staff_minutes(call)
            st.per_day[started.date()]["outbound"] += 1
        else:
            st.answered += 1
            st.answered_minutes += _staff_minutes(call)
            st.per_day[started.date()]["staff"] += 1
            agent = call.agent_call
            if agent is not None and rep.day_from <= agent.started.date() <= rep.day_to:
                st.from_agent += 1  # counted once, as a staff call
                st.per_day[agent.started.date()]["agent"] -= 1
        st.outcomes[data.get("outcome", "") if call.data else ""] += 1
        st.follow_ups += bool(data.get("follow_up_needed"))
        st.emergency_words += bool(data.get("red_flags"))
    rep.staff = st
    return rep


def staff_outcome_name(key: str) -> str:
    return STAFF_OUTCOMES.get(key, key.replace("_", " ").capitalize())


# ---- charts -------------------------------------------------------------------------------------------------------

W, H, PAD_L, PAD_B, PAD_T = 760, 200, 34, 22, 8


def _nice_max(v: int) -> int:
    for step in (1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000):
        if v <= step * 4:
            return max(step * 4, 4) if v else 4
    return v


def _grid(top: int) -> str:
    plot_h = H - PAD_B - PAD_T
    out = []
    for i in range(5):
        v = top * i // 4
        y = PAD_T + plot_h - plot_h * i / 4
        out.append(f'<line x1="{PAD_L}" x2="{W}" y1="{y:.1f}" y2="{y:.1f}" class="grid"/>'
                   f'<text x="{PAD_L - 6}" y="{y + 4:.1f}" class="axis" text-anchor="end">{v}</text>')
    return "".join(out)


def _bar_path(x: float, y: float, w: float, h: float, round_top: bool) -> str:
    r = min(4.0, w / 2, h) if round_top else 0
    return (f"M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} H{x + w - r:.1f} "
            f"Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{y + h:.1f} Z")


def _stacked_days_svg(per_day: dict[date, Counter], series: list[tuple[str, str, str]], label: str) -> str:
    days = list(per_day)
    top = _nice_max(max((sum(per_day[d].get(k, 0) for k, _, _ in series) for d in days), default=0))
    plot_w, plot_h = W - PAD_L, H - PAD_B - PAD_T
    slot = plot_w / max(1, len(days))
    bw = max(2.0, min(28.0, slot * 0.7))
    parts = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="{escape(label)}">', _grid(top)]
    label_every = max(1, round(len(days) / 10))
    for i, d in enumerate(days):
        c = per_day[d]
        x = PAD_L + i * slot + (slot - bw) / 2
        y = PAD_T + plot_h
        stack = [(k, n, name, color) for k, name, color in series if (n := c.get(k, 0)) > 0]
        total = sum(n for _, n, _, _ in stack)
        tip = escape(f"{d:%a %b} {d.day}: {total} calls" + "".join(f"\n{name}: {n}" for _, n, name, _ in stack))
        for j, (k, n, name, color) in enumerate(stack):
            h = plot_h * n / top
            y -= h
            seg_h = max(0.0, h - (2 if j < len(stack) - 1 else 0))  # 2px gap between stacked segments
            parts.append(f'<path d="{_bar_path(x, y + (h - seg_h), bw, seg_h, j == len(stack) - 1)}" fill="{color}">'
                         f"<title>{tip}</title></path>")
        parts.append(f'<rect x="{PAD_L + i * slot:.1f}" y="{PAD_T}" width="{slot:.1f}" height="{plot_h}" '
                     f'fill="transparent"><title>{tip}</title></rect>')  # a hover target bigger than the bar
        if i % label_every == 0:
            parts.append(f'<text x="{x + bw / 2:.1f}" y="{H - 6}" class="axis" text-anchor="middle">'
                         f"{d.month}/{d.day}</text>")
    parts.append("</svg>")
    return "".join(parts)


def calls_per_day_svg(rep: Report) -> str:
    return _stacked_days_svg(rep.per_day, OUTCOMES, "Agent calls per day by outcome")


def all_calls_per_day_svg(rep: Report) -> str:
    return _stacked_days_svg(rep.staff.per_day if rep.staff else {}, HANDLED_BY, "All calls per day by who handled them")


def calls_by_hour_svg(rep: Report) -> str:
    hours = [h for h in range(24) if rep.per_hour.get(h)] or [8, 17]
    first, last = min(min(hours), 7), max(max(hours), 18)
    span = list(range(first, last + 1))
    top = _nice_max(max(rep.per_hour.values(), default=0))
    plot_w, plot_h = W - PAD_L, H - PAD_B - PAD_T
    slot = plot_w / len(span)
    bw = min(28.0, slot * 0.7)
    parts = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="Calls by hour of day">', _grid(top)]
    for i, h in enumerate(span):
        n = rep.per_hour.get(h, 0)
        x = PAD_L + i * slot + (slot - bw) / 2
        bh = plot_h * n / top
        label = f"{(h % 12) or 12} {'AM' if h < 12 else 'PM'}"
        tip = escape(f"{label}: {n} call{'s' if n != 1 else ''}")
        if n:
            parts.append(f'<path d="{_bar_path(x, PAD_T + plot_h - bh, bw, bh, True)}" fill="{BAR}"><title>{tip}</title></path>')
        parts.append(f'<rect x="{PAD_L + i * slot:.1f}" y="{PAD_T}" width="{slot:.1f}" height="{plot_h}" '
                     f'fill="transparent"><title>{tip}</title></rect>')
        parts.append(f'<text x="{x + bw / 2:.1f}" y="{H - 6}" class="axis" text-anchor="middle">{label}</text>')
    parts.append("</svg>")
    return "".join(parts)


def flow_name(key: str) -> str:
    return FLOW_NAMES.get(key, key.replace("_", " ").capitalize() if key != "unknown" else "Not recorded")


def request_name(key: str) -> str:
    return REQUEST_NAMES.get(key, key.capitalize())
