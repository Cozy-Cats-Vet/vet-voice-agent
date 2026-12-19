"""Join the recordings of one call (a transfer or park makes several) using the UCM's AMI Linkedid.

Ported from call-log's call_grouping/. Each AMI Newchannel is a call leg; every leg of one original call
shares a Linkedid. A recording is matched to a leg that started within `group_window_s` of its file-name time
and agrees on the caller number or the extension; if those legs belong to more than one call, or none agree,
the recording stays on its own (never a guess). Without AMI, every recording is its own call.
"""

from __future__ import annotations

import logging

from .filenames import now_iso
from .store import CallLogStore

log = logging.getLogger("vetagent.calllog.grouping")


def _value(event: dict, name: str) -> str | None:
    for k, v in event.items():
        if k.lower() == name.lower():
            v = (v or "").strip()
            return v if v and v.lower() not in ("<unknown>", "unknown") else None
    return None


def on_ami_event(store: CallLogStore, event: dict) -> None:
    name = _value(event, "Event")
    if name not in ("Newchannel", "Hangup"):
        return
    uniqueid = _value(event, "Uniqueid")
    if not uniqueid:
        return
    if name == "Newchannel":
        store.record_leg(uniqueid, linkedid=_value(event, "Linkedid"), callerid_num=_value(event, "CallerIDNum"),
                         exten=_value(event, "Exten"), channel=_value(event, "Channel"), started_at=now_iso())
    else:
        store.record_hangup(uniqueid, now_iso(), _value(event, "Cause-txt"))


def _agrees(job: dict, leg: dict) -> bool:
    d = lambda n: "".join(c for c in (n or "") if c.isdigit())[-10:]  # noqa: E731
    number = job["call_direction"] == "inbound" and job["remote_number"] and d(leg.get("callerid_num")) == d(job["remote_number"])
    extension = job["extension"] and leg.get("exten") == job["extension"]
    return bool(number or extension)


def pick_leg(job: dict, legs: list[dict]) -> dict | None:
    """The leg this recording belongs to, or None. A leg must agree on the caller number or the extension, even
    when it is the only one nearby: a lone leg is often another call (AMI missed this one's legs)."""
    agreeing = [leg for leg in legs if _agrees(job, leg)]
    linked = {leg["linkedid"] for leg in agreeing}
    return agreeing[0] if len(linked) == 1 else None


def correlate_once(store: CallLogStore, window_s: float) -> int:
    matched = 0
    for job in store.jobs_to_correlate():
        try:
            leg = pick_leg(job, store.legs_near(job["call_started_at"], window_s))
            if leg:
                store.set_linkedid(job["id"], leg["linkedid"])
                matched += 1
        except Exception:
            log.warning("could not group recording %s", job["id"], exc_info=True)
    return matched
