"""Live status of the agent: which calls it has now, and whether it is up and registered with the phone system.

The agent (`python -m vetagent run`) writes this to a small JSON file next to the call records; the portal
(`python -m vetagent web`, a separate process) reads it for the Live page. The file is rewritten on every change
and at least every `HEARTBEAT_S` seconds, so the portal can tell a quiet agent from one that has stopped.

Only what the page shows is written: start time, caller number, client name, urgency so far (and how many
emergency checks fired), what is happening now and how many times the front desk was tried. Nothing the caller said.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

HEARTBEAT_S = 10
STALE_AFTER_S = 3 * HEARTBEAT_S  # the portal treats an older file as "agent not running"

# What a call is doing now, as shown on the page.
TALKING = "talking"
RINGING = "ringing the front desk"
RECORDING = "recording a voice message"
TRANSFERRED = "handed to staff"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class LiveCalls:
    """Thread-safe: SIP callbacks (main thread) and call sessions (asyncio thread) both update it."""

    def __init__(self, path: Path | None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._calls: dict[str, dict] = {}
        self._agent: dict = {"started_at": _now(), "registered": False, "registration": ""}

    def registration(self, active: bool, text: str) -> None:
        with self._lock:
            self._agent.update(registered=bool(active), registration=text)
        self.write()

    def add(self, ref: str, caller_number: str, started_at: datetime | None = None) -> None:
        with self._lock:
            self._calls[ref] = {"ref": ref, "caller_number": caller_number, "client_name": "",
                                "started_at": (started_at or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
                                "status": TALKING, "status_since": _now(), "transfer_attempts": 0,
                                "urgency": "routine", "red_flags": 0}
        self.write()

    def update(self, ref: str, **fields) -> None:
        with self._lock:
            call = self._calls.get(ref)
            if call is None:
                return
            if "status" in fields and fields["status"] != call.get("status"):
                call["status_since"] = _now()
            call.update({k: v for k, v in fields.items() if v is not None})
        self.write()

    def remove(self, ref: str) -> None:
        with self._lock:
            found = self._calls.pop(ref, None)
        if found is not None:
            self.write()

    def snapshot(self) -> dict:
        with self._lock:
            calls = sorted((dict(c) for c in self._calls.values()), key=lambda c: c["started_at"])
            return {"updated_at": _now(), "agent": dict(self._agent), "calls": calls}

    def write(self) -> None:
        if self.path is None:
            return
        data = self.snapshot()
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, indent=1))
            os.replace(tmp, self.path)  # a reader never sees half a file
        except OSError as exc:
            log.warning("could not write the live call status to %s: %s", self.path, exc)

    def clear(self) -> None:
        """On shutdown: no calls, and the agent is no longer registered."""
        with self._lock:
            self._calls.clear()
            self._agent.update(registered=False, registration="stopped")
        self.write()


def read_status(path: Path, now: datetime | None = None) -> dict:
    """For the portal: the agent's status file, with `running` false when it's missing or stale."""
    now = now or datetime.now(timezone.utc)
    try:
        data = json.loads(Path(path).read_text())
        updated = datetime.fromisoformat(data["updated_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"running": False, "updated_at": None, "agent": {}, "calls": []}
    age = (now - updated).total_seconds()
    data["running"] = age <= STALE_AFTER_S and data.get("agent", {}).get("registration") != "stopped"
    data["age_s"] = round(age)
    if not data["running"]:
        data["calls"] = []  # an agent that stopped has no calls, whatever it last wrote
    return data
