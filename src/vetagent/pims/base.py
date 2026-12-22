"""PIMS interface used by the agent. Any practice-management system plugs in here."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, Field


class Patient(BaseModel):
    id: str
    name: str
    species: str = ""
    breed: str = ""
    sex: str = ""
    birth_date: str = ""
    weight_lbs: float | None = None
    alerts: list[str] = Field(default_factory=list)
    last_visit: str = ""
    upcoming_appointments: list[str] = Field(default_factory=list)


class Client(BaseModel):
    id: str
    first_name: str
    last_name: str
    phones: list[str] = Field(default_factory=list)
    email: str = ""
    patients: list[Patient] = Field(default_factory=list)


class Communication(BaseModel):
    """One phone conversation, written back to the client's record."""

    client_id: str | None
    agent_name: str = ""  # clinic.agent_name, so staff see who took the call
    patient_ids: list[str] = Field(default_factory=list)
    caller_number: str
    started_at: datetime
    ended_at: datetime
    direction: str = "inbound"
    channel: str = "phone"
    summary: str
    urgency: str = "routine"
    reason: str = ""
    outcome: str = ""
    transcript: str = ""
    requests: list[dict] = Field(default_factory=list)


class Slot(BaseModel):
    start: datetime
    end: datetime
    provider_id: str | None = None
    provider_name: str = ""


class AppointmentRequest(BaseModel):
    """An appointment created as pending: staff must approve it before it is booked."""

    client_id: str
    patient_id: str
    type_id: str
    type_name: str
    start: datetime
    end: datetime
    provider_id: str | None = None
    chief_complaint: str = ""
    alternative_times: str = ""
    staff_notes: str = ""
    urgency: str = "routine"


class PimsClient(Protocol):
    async def find_clients_by_phone(self, phone: str) -> list[Client]: ...

    async def find_clients_by_name(self, last_name: str, first_name: str | None = None) -> list[Client]: ...

    async def log_communication(self, comm: Communication) -> str:
        """Record the call on the client's file. Returns the PIMS record id."""
        ...

    async def find_open_slots(self, type_id: str, start: datetime, end: datetime, duration_minutes: int) -> list[Slot]:
        """Open appointment slots of this type between start and end."""
        ...

    async def create_appointment_request(self, req: AppointmentRequest) -> str:
        """Create the appointment as a pending request for staff approval. Returns its id."""
        ...


def normalize_phone(raw: str) -> str:
    """Keep the last 10 digits (US numbers)."""
    digits = re.sub(r"\D", "", raw or "")
    return digits[-10:]
