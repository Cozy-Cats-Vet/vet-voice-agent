"""In-memory PIMS backed by a YAML file, for development and demos."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from .base import AppointmentRequest, Client, Communication, Slot, normalize_phone

log = logging.getLogger(__name__)


class MockPims:
    def __init__(self, data_path: Path | None = None, clients: list[Client] | None = None):
        if clients is None:
            raw = yaml.safe_load(Path(data_path).read_text()) if data_path else {}
            clients = [Client.model_validate(c) for c in (raw or {}).get("clients", [])]
        self.clients = clients
        self.communications: list[Communication] = []
        self.appointment_requests: list[AppointmentRequest] = []
        # Fake schedule: Mon-Sat 9:00-17:00, every 30 minutes, one doctor.
        self.open_hour, self.close_hour, self.step_minutes = 9, 17, 30
        self.taken: set[datetime] = set()

    async def find_clients_by_phone(self, phone: str) -> list[Client]:
        target = normalize_phone(phone)
        if not target:
            return []
        return [c for c in self.clients if any(normalize_phone(p) == target for p in c.phones)]

    async def find_clients_by_name(self, last_name: str, first_name: str | None = None) -> list[Client]:
        out = [c for c in self.clients if c.last_name.lower() == last_name.strip().lower()]
        if first_name:
            out = [c for c in out if c.first_name.lower() == first_name.strip().lower()] or out
        return out

    async def log_communication(self, comm: Communication) -> str:
        self.communications.append(comm)
        rec_id = f"MOCK-COMM-{len(self.communications)}"
        log.info("mock PIMS: logged communication %s for client %s: %s", rec_id, comm.client_id, comm.summary)
        return rec_id

    async def find_open_slots(self, type_id: str, start: datetime, end: datetime, duration_minutes: int) -> list[Slot]:
        out: list[Slot] = []
        day = start.replace(hour=0, minute=0, second=0, microsecond=0)
        while day < end:
            if day.weekday() != 6:  # closed Sundays
                t = day.replace(hour=self.open_hour)
                close = day.replace(hour=self.close_hour)
                while t + timedelta(minutes=duration_minutes) <= close:
                    if start <= t and t + timedelta(minutes=duration_minutes) <= end and t not in self.taken:
                        out.append(Slot(start=t, end=t + timedelta(minutes=duration_minutes),
                                        provider_id="D1", provider_name="Dr. Rivera"))
                    t += timedelta(minutes=self.step_minutes)
            day += timedelta(days=1)
        return out

    async def create_appointment_request(self, req: AppointmentRequest) -> str:
        if req.start in self.taken:
            raise ValueError("slot no longer available")
        self.taken.add(req.start)
        self.appointment_requests.append(req)
        rec_id = f"MOCK-APPT-{len(self.appointment_requests)}"
        log.info("mock PIMS: appointment request %s %s for %s at %s (pending approval)",
                 rec_id, req.type_name, req.patient_id, req.start.isoformat())
        return rec_id
