"""NectarVet adapter (GraphQL API, https://docs.nectarvet.com/).

How the API works (from the docs):
- One GraphQL endpoint: POST {host}/graphql. Sandbox host https://qa.nectar.vet,
  production https://app.nectarvet.com.
- OAuth 2.0 client credentials: POST {host}/api/public/oauth/token with
  client_id / client_secret / grant_type=client_credentials. Tokens last 900 s
  and there is no refresh token, so we cache one and fetch a new one shortly
  before it expires.
- Every call sends Authorization: Bearer <token>, X-Auth-Type: server and
  X-Clinic-Name: <clinic code> (sandbox clinic code: 8z85zc).
- A missing permission returns HTTP 200 with an "errors" list, so every
  response's errors list is checked.
- 600 calls per minute per key.

Permissions to ask NectarVet for (names follow their <resource>_read/_write
pattern; confirm exact names with your NectarVet contact): clients read,
patients read, communications write. Appointment permissions come later.

Things to confirm in the sandbox (marked VERIFY below):
- The phone format clientsByPhoneNum expects.
- Whether CommunicationCreateSchema.patientId takes PatientSchema.id or .patientId.

Read-only mode (pims.nectarvet.read_only): lookups still call the real API, but the two
writes (addCommunication and addOnlineAppointment) are not sent. Each is logged at WARNING
with the full variables it would have sent, and returns a made-up id starting "readonly-"
so the rest of the call carries on as normal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timedelta

import httpx

from .base import AppointmentRequest, Client, Communication, Patient, Slot, normalize_phone

log = logging.getLogger(__name__)

CLIENT_FIELDS = """
  id firstName lastName phoneH phoneW emailH
  clientInfo { familyId clientStatus warnings }
"""

PATIENT_FIELDS = """
  id patientId firstName species breed gender spayNeuter dateOfBirth weightLbs warnings status
"""

Q_CLIENTS_BY_PHONE = f"""
query ClientsByPhoneNum($phoneNumber: String!) {{
  clientsByPhoneNum(phoneNumber: $phoneNumber) {{ {CLIENT_FIELDS} }}
}}"""

Q_CLIENT_SEARCH = f"""
query ClientSearch($filter: ClientQueryFilter, $pagination: PaginationFilter) {{
  clientSearch(filter: $filter, pagination: $pagination) {{
    edges {{ node {{ {CLIENT_FIELDS} }} }}
  }}
}}"""

Q_CLIENT_PATIENTS = f"""
query ClientPatients($clientId: ID!) {{
  clientPatients(clientId: $clientId) {{ {PATIENT_FIELDS} }}
}}"""

M_ADD_COMMUNICATION = """
mutation AddCommunication($input: CommunicationCreateSchema!) {
  addCommunication(input: $input) { id }
}"""

Q_AVAILABLE_SLOTS = """
query GetAvailableAppointmentSlots($startDatetime: datetime!, $endDatetime: datetime!, $type: ID!,
                                   $employeeId: ID, $metaLocation: String) {
  getAvailableAppointmentSlots(startDatetime: $startDatetime, endDatetime: $endDatetime, type: $type,
                               employeeId: $employeeId, metaLocation: $metaLocation) {
    startDatetime endDatetime employeeUid employee { firstName lastName }
  }
}"""

M_ADD_ONLINE_APPOINTMENT = """
mutation AddOnlineAppointment($input: AppointmentCreateSchema!) {
  addOnlineAppointment(input: $input) { appointmentId status }
}"""

Q_APPOINTMENT_TYPES = """
query AppointmentTypes {
  appointmentTypes { id name category defaultMinutes directOnlineEnabled depositRequired deletedAt }
}"""

Q_NOTE_TYPES = """
query CommunicationNoteTypes { communicationNoteTypes { key name isClientCommunication enabled } }
"""


class NectarVetError(RuntimeError):
    pass


class NectarVetClient:
    def __init__(
        self,
        host: str,
        client_id: str,
        client_secret: str,
        clinic_code: str,
        employee_id: str,
        communication_type: str = "PHONE",
        location: str = "",
        timeout_s: float = 5.0,
        read_only: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        missing = [n for n, v in {"host": host, "client_id": client_id, "client_secret": client_secret,
                                  "clinic_code": clinic_code}.items() if not v]
        if missing:
            raise ValueError(f"NectarVet settings missing: {', '.join(missing)} (pims.nectarvet in settings.yaml)")
        self.host = host.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.clinic_code = clinic_code
        self.employee_id = employee_id
        self.communication_type = communication_type
        self.location = location or None
        self.read_only = read_only
        if read_only:
            log.warning("NectarVet is in read-only mode: lookups use the real API, call notes and appointment "
                        "requests are logged instead of sent (pims.nectarvet.read_only)")
        self._http = httpx.AsyncClient(timeout=timeout_s, transport=transport)
        self._token: str | None = None
        self._token_expires = 0.0
        self._token_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---- transport ---------------------------------------------------------

    async def _get_token(self, force: bool = False) -> str:
        async with self._token_lock:
            if not force and self._token and time.monotonic() < self._token_expires - 60:
                return self._token
            resp = await self._http.post(
                f"{self.host}/api/public/oauth/token",
                json={"client_id": self.client_id, "client_secret": self.client_secret,
                      "grant_type": "client_credentials"},
            )
            if resp.status_code != 200:
                raise NectarVetError(f"token request failed ({resp.status_code}): {resp.text[:200]}")
            body = resp.json()
            self._token = body["access_token"]
            self._token_expires = time.monotonic() + float(body.get("expires_in", 900))
            return self._token

    async def graphql(self, query: str, variables: dict | None = None) -> dict:
        for attempt in (1, 2):
            token = await self._get_token(force=attempt == 2)
            resp = await self._http.post(
                f"{self.host}/graphql",
                json={"query": query, "variables": variables or {}},
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Auth-Type": "server",
                    "X-Clinic-Name": self.clinic_code,
                },
            )
            if resp.status_code == 401 and attempt == 1:
                continue  # token expired or revoked: get a fresh one once
            if resp.status_code != 200:
                raise NectarVetError(f"NectarVet API {resp.status_code}: {resp.text[:300]}")
            body = resp.json()
            if body.get("errors"):
                msgs = "; ".join(str(e.get("message", e))[:300] for e in body["errors"])
                raise NectarVetError(f"NectarVet GraphQL error: {msgs}")
            return body.get("data") or {}
        raise NectarVetError("NectarVet authentication failed")

    # ---- PimsClient --------------------------------------------------------

    async def find_clients_by_phone(self, phone: str) -> list[Client]:
        number = normalize_phone(phone)
        if not number:
            return []
        # VERIFY: phone format accepted by clientsByPhoneNum (digits only assumed).
        data = await self.graphql(Q_CLIENTS_BY_PHONE, {"phoneNumber": number})
        return await self._with_patients(data.get("clientsByPhoneNum") or [])

    async def find_clients_by_name(self, last_name: str, first_name: str | None = None) -> list[Client]:
        search = f"{first_name} {last_name}".strip() if first_name else last_name
        data = await self.graphql(Q_CLIENT_SEARCH, {"filter": {"search": search}, "pagination": None})
        nodes = [e["node"] for e in (data.get("clientSearch") or {}).get("edges", []) if e.get("node")]
        # Keep it small for the phone conversation.
        return await self._with_patients(nodes[:5])

    def _skip_write(self, operation: str, variables: dict) -> str:
        """Read-only mode: log the write that would have been sent and return a made-up id."""
        fake_id = f"readonly-{uuid.uuid4().hex[:8]}"
        log.warning("NectarVet read-only: skipped %s (would-be id %s), variables: %s",
                    operation, fake_id, json.dumps(variables, default=str, ensure_ascii=False))
        return fake_id

    def _require_employee(self, what: str) -> None:
        if self.employee_id:
            return
        if self.read_only:
            log.warning("pims.nectarvet.employee_id is empty; the real %s would be refused", what)
            return
        raise NectarVetError(f"pims.nectarvet.employee_id is required {what}")

    async def log_communication(self, comm: Communication) -> str:
        self._require_employee("to log communications")
        body = ""
        for r in comm.requests:
            if r.get("type") == "appointment" and r.get("new_client"):
                body += (
                    f"ACTION: NEW CLIENT - call {r.get('callback_number') or 'number unknown'} to register, "
                    f"collect the registration fee and appointment prepayment, and confirm the appointment.\n"
                )
        body += (
            f"Call with {comm.agent_name + ', ' if comm.agent_name else ''}the AI phone agent ({comm.urgency}). {comm.summary}\n"
            f"Outcome: {comm.outcome}\n"
            f"Caller number: {comm.caller_number}\n"
        )
        for r in comm.requests:
            body += f"Request: {r}\n"
        if comm.transcript:
            body += f"\nTranscript:\n{comm.transcript}"
        variables = {
            "input": {
                "clientId": comm.client_id,
                # VERIFY: PatientSchema.id vs .patientId; we pass the value stored as Patient.id (PatientSchema.id).
                "patientId": comm.patient_ids[0] if comm.patient_ids else None,
                "employeeId": self.employee_id,
                "communicationType": self.communication_type,
                "communication": body,
                "contactDatetime": comm.started_at.isoformat(),
            }
        }
        if self.read_only:
            return self._skip_write("addCommunication", variables)
        data = await self.graphql(M_ADD_COMMUNICATION, variables)
        return str((data.get("addCommunication") or {}).get("id", ""))

    async def find_open_slots(self, type_id: str, start: datetime, end: datetime, duration_minutes: int) -> list[Slot]:
        if not type_id:
            raise NectarVetError("this visit type has no NectarVet appointment type id (booking.types[].pims_type_id)")
        data = await self.graphql(
            Q_AVAILABLE_SLOTS,
            {"startDatetime": start.isoformat(), "endDatetime": end.isoformat(), "type": type_id,
             "employeeId": None, "metaLocation": self.location},
        )
        # VERIFY: whether each returned event is one bookable slot or a wider availability
        # window. Both are handled: windows are cut into slots of the visit's length.
        slots: list[Slot] = []
        step = timedelta(minutes=duration_minutes)
        for ev in data.get("getAvailableAppointmentSlots") or []:
            ev_start = _parse_dt(ev["startDatetime"], start.tzinfo)
            ev_end = _parse_dt(ev["endDatetime"], start.tzinfo)
            emp = ev.get("employee") or {}
            name = " ".join(x for x in (emp.get("firstName"), emp.get("lastName")) if x)
            t = ev_start
            while t + step <= ev_end:
                if start <= t and t + step <= end:
                    slots.append(Slot(start=t, end=t + step, provider_id=ev.get("employeeUid"), provider_name=name))
                t += step
        slots.sort(key=lambda s: s.start)
        return slots

    async def create_appointment_request(self, req: AppointmentRequest) -> str:
        self._require_employee("(creatorUid for appointment requests)")
        variables = {
            "input": {
                "creatorUid": self.employee_id,
                "startDatetime": req.start.isoformat(),
                "endDatetime": req.end.isoformat(),
                "assignedUid": req.provider_id,
                "clientId": req.client_id,
                "patientId": req.patient_id,
                "appointmentTypeId": req.type_id,
                # Pending until staff accept it, like NectarVet's own online booking requests.
                # VERIFY in the sandbox that these show up in the online-request queue.
                "status": "ONLINE_REQUESTED",
                "isOnlineRequest": True,
                "chiefComplaint": req.chief_complaint,
                "alternativeTimes": req.alternative_times or None,
                "staffNotes": req.staff_notes,
                "metaLocation": self.location,
            }
        }
        if self.read_only:
            return self._skip_write("addOnlineAppointment", variables)
        data = await self.graphql(M_ADD_ONLINE_APPOINTMENT, variables)
        appt = data.get("addOnlineAppointment") or {}
        if appt.get("status") and appt["status"] not in ("ONLINE_REQUESTED", "NOT_CONFIRMED"):
            log.warning("NectarVet created appointment %s with status %s (expected a pending request)",
                        appt.get("appointmentId"), appt["status"])
        return str(appt.get("appointmentId", ""))

    async def appointment_types(self) -> list[dict]:
        """Helper for setup: the clinic's appointment types, to fill in booking.types[].pims_type_id."""
        data = await self.graphql(Q_APPOINTMENT_TYPES)
        return [t for t in data.get("appointmentTypes") or [] if not t.get("deletedAt")]

    async def communication_note_types(self) -> list[dict]:
        """Helper for setup: lists the clinic's note types (pick the key for phone calls)."""
        data = await self.graphql(Q_NOTE_TYPES)
        return data.get("communicationNoteTypes") or []

    # ---- mapping -----------------------------------------------------------

    async def _with_patients(self, raw_clients: list[dict]) -> list[Client]:
        out: list[Client] = []
        for raw in raw_clients:
            data = await self.graphql(Q_CLIENT_PATIENTS, {"clientId": raw["id"]})
            patients = [
                _to_patient(p)
                for p in data.get("clientPatients") or []
                if (p.get("status") or "ACTIVE") == "ACTIVE"
            ]
            out.append(
                Client(
                    id=str(raw["id"]),
                    first_name=raw.get("firstName") or "",
                    last_name=raw.get("lastName") or "",
                    phones=[normalize_phone(x) for x in (raw.get("phoneH"), raw.get("phoneW")) if x],
                    email=raw.get("emailH") or "",
                    patients=patients,
                )
            )
        return out


def _to_patient(p: dict) -> Patient:
    sex = (p.get("gender") or "").lower()
    if p.get("spayNeuter") is True:
        sex = f"{sex} {'spayed' if sex == 'female' else 'neutered'}".strip()
    warnings = p.get("warnings") or ""
    return Patient(
        id=str(p.get("id")),
        name=p.get("firstName") or "",
        species=p.get("species") or "",
        breed=p.get("breed") or "",
        sex=sex,
        birth_date=(p.get("dateOfBirth") or "")[:10],
        weight_lbs=p.get("weightLbs"),
        alerts=[warnings] if warnings else [],
    )


def _parse_dt(value: str, default_tz) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(default_tz) if default_tz else dt
