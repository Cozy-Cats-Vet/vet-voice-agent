"""NectarVet GraphQL client against a mocked HTTP transport shaped like the docs."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from vetagent.pims.base import Communication
from vetagent.pims.nectarvet import NectarVetClient, NectarVetError

HOST = "https://qa.nectar.vet"


class FakeNectar:
    def __init__(self, permission_error=False, expire_first=False):
        self.tokens_issued = 0
        self.calls = []
        self.permission_error = permission_error
        self.expire_first = expire_first

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/public/oauth/token":
            body = json.loads(request.content)
            assert body["grant_type"] == "client_credentials"
            self.tokens_issued += 1
            return httpx.Response(200, json={"access_token": f"tok{self.tokens_issued}", "token_type": "Bearer", "expires_in": 900})
        assert request.url.path == "/graphql"
        assert request.headers["X-Auth-Type"] == "server"
        assert request.headers["X-Clinic-Name"] == "8z85zc"
        if self.expire_first and request.headers["Authorization"] == "Bearer tok1":
            return httpx.Response(401, json={"message": "Token expired"})
        payload = json.loads(request.content)
        self.calls.append(payload)
        q = payload["query"]
        if self.permission_error:
            return httpx.Response(200, json={"data": None, "errors": [{"message": "PermissionError", "path": ["x"]}]})
        if "clientsByPhoneNum" in q:
            return httpx.Response(200, json={"data": {"clientsByPhoneNum": [
                {"id": "u1", "firstName": "Dana", "lastName": "Morales", "phoneH": "(410) 555-0142", "phoneW": None,
                 "emailH": "d@example.com", "clientInfo": {"familyId": "f1", "clientStatus": "ACTIVE", "warnings": None}}]}})
        if "clientPatients" in q:
            return httpx.Response(200, json={"data": {"clientPatients": [
                {"id": "p1", "patientId": "p1", "firstName": "Biscuit", "species": "dog", "breed": "Lab", "gender": "MALE",
                 "spayNeuter": True, "dateOfBirth": "2019-04-02T00:00:00", "weightLbs": 72.0, "warnings": "Bites", "status": "ACTIVE"},
                {"id": "p2", "patientId": "p2", "firstName": "Old", "species": "cat", "status": "DECEASED"}]}})
        if "addCommunication" in q:
            return httpx.Response(200, json={"data": {"addCommunication": {"id": "comm9"}}})
        return httpx.Response(400, json={"detail": "unexpected"})


def client(fake, employee_id="emp1"):
    return NectarVetClient(HOST, "id", "secret", "8z85zc", employee_id, transport=httpx.MockTransport(fake))


async def test_lookup_by_phone_maps_fields_and_reuses_token():
    fake = FakeNectar()
    nv = client(fake)
    found = await nv.find_clients_by_phone("+1 (410) 555-0142")
    assert fake.calls[0]["variables"] == {"phoneNumber": "4105550142"}
    assert len(found) == 1 and found[0].first_name == "Dana" and found[0].phones == ["4105550142"]
    pets = found[0].patients
    assert [p.name for p in pets] == ["Biscuit"]  # deceased patient filtered out
    assert pets[0].sex == "male neutered" and pets[0].birth_date == "2019-04-02" and pets[0].alerts == ["Bites"]
    await nv.find_clients_by_phone("4105550142")
    assert fake.tokens_issued == 1  # cached for 15 minutes


async def test_expired_token_is_refreshed_once():
    fake = FakeNectar(expire_first=True)
    found = await client(fake).find_clients_by_phone("4105550142")
    assert found and fake.tokens_issued == 2


async def test_permission_errors_raise():
    with pytest.raises(NectarVetError, match="PermissionError"):
        await client(FakeNectar(permission_error=True)).find_clients_by_phone("4105550142")


async def test_log_communication():
    fake = FakeNectar()
    now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    comm = Communication(client_id="u1", patient_ids=["p1"], caller_number="4105550142", started_at=now, ended_at=now,
                         summary="Wellness exam requested.", outcome="appointment requested", transcript="caller: hi", agent_name="Mia")
    rec = await client(fake).log_communication(comm)
    assert rec == "comm9"
    inp = fake.calls[-1]["variables"]["input"]
    assert inp["clientId"] == "u1" and inp["patientId"] == "p1" and inp["employeeId"] == "emp1"
    assert inp["communicationType"] == "PHONE" and "Wellness exam requested." in inp["communication"]
    assert "Call with Mia, the AI phone agent" in inp["communication"]


async def test_new_client_request_flagged_first_in_note():
    fake = FakeNectar()
    now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    comm = Communication(client_id=None, caller_number="6000", started_at=now, ended_at=now, summary="New kitten exam.",
                         requests=[{"type": "appointment", "new_client": True, "callback_number": "4105559999"}])
    await client(fake).log_communication(comm)
    note = fake.calls[-1]["variables"]["input"]["communication"]
    assert note.startswith("ACTION: NEW CLIENT - call 4105559999 to register")


async def test_log_communication_requires_employee():
    now = datetime.now(timezone.utc)
    comm = Communication(client_id="u1", caller_number="1", started_at=now, ended_at=now, summary="x")
    with pytest.raises(NectarVetError, match="employee_id"):
        await client(FakeNectar(), employee_id="").log_communication(comm)


class FakeNectarBooking(FakeNectar):
    def __init__(self, windows):
        super().__init__()
        self.windows = windows

    def __call__(self, request):
        if request.url.path == "/graphql":
            payload = json.loads(request.content)
            if "getAvailableAppointmentSlots" in payload["query"]:
                self.calls.append(payload)
                return httpx.Response(200, json={"data": {"getAvailableAppointmentSlots": self.windows}})
            if "addOnlineAppointment" in payload["query"]:
                self.calls.append(payload)
                return httpx.Response(200, json={"data": {"addOnlineAppointment": {"appointmentId": "a77", "status": "ONLINE_REQUESTED"}}})
        return super().__call__(request)


async def test_slots_cut_windows_into_visits():
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("America/New_York")
    fake = FakeNectarBooking([
        {"startDatetime": "2026-12-22T14:00:00Z", "endDatetime": "2026-12-22T15:00:00Z", "employeeUid": "e1",
         "employee": {"firstName": "Ana", "lastName": "Rivera"}},  # a one-hour window -> two 30-min slots
    ])
    nv = client(fake)
    start = datetime(2026, 12, 21, 0, 0, tzinfo=tz)
    slots = await nv.find_open_slots("type1", start, datetime(2026, 12, 31, tzinfo=tz), 30)
    assert [s.start.strftime("%H:%M") for s in slots] == ["09:00", "09:30"]  # converted to clinic time
    assert slots[0].provider_id == "e1" and slots[0].provider_name == "Ana Rivera"
    assert fake.calls[0]["variables"]["type"] == "type1"


async def test_slots_require_type_id():
    nv = client(FakeNectarBooking([]))
    with pytest.raises(NectarVetError, match="pims_type_id"):
        await nv.find_open_slots("", datetime.now(timezone.utc), datetime.now(timezone.utc), 30)


async def test_create_request_is_pending_online_request():
    from vetagent.pims.base import AppointmentRequest

    fake = FakeNectarBooking([])
    start = datetime(2026, 12, 22, 14, 0, tzinfo=timezone.utc)
    rid = await client(fake).create_appointment_request(AppointmentRequest(
        client_id="u1", patient_id="p1", type_id="type1", type_name="Wellness", start=start,
        end=start.replace(minute=30), provider_id="e1", chief_complaint="annual", alternative_times="Wed AM",
        staff_notes="needs approval"))
    assert rid == "a77"
    inp = fake.calls[-1]["variables"]["input"]
    assert inp["status"] == "ONLINE_REQUESTED" and inp["isOnlineRequest"] is True
    assert inp["creatorUid"] == "emp1" and inp["assignedUid"] == "e1" and inp["appointmentTypeId"] == "type1"
    assert inp["alternativeTimes"] == "Wed AM"


# ---- read-only mode ----------------------------------------------------------


def ro_client(fake, employee_id="emp1"):
    return NectarVetClient(HOST, "id", "secret", "8z85zc", employee_id, read_only=True,
                           transport=httpx.MockTransport(fake))


async def test_read_only_still_looks_up_clients():
    fake = FakeNectar()
    found = await ro_client(fake).find_clients_by_phone("4105550142")
    assert found and found[0].first_name == "Dana"
    assert any("clientsByPhoneNum" in c["query"] for c in fake.calls)


async def test_read_only_skips_call_note_and_logs_payload(caplog):
    fake = FakeNectar()
    now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    comm = Communication(client_id="u1", patient_ids=["p1"], caller_number="4105550142", started_at=now, ended_at=now,
                         summary="Wellness exam requested.", outcome="appointment requested")
    with caplog.at_level("WARNING", logger="vetagent.pims.nectarvet"):
        rec = await ro_client(fake).log_communication(comm)
    assert rec.startswith("readonly-")
    assert not any("addCommunication" in c["query"] for c in fake.calls)
    logged = [r.getMessage() for r in caplog.records if "skipped addCommunication" in r.getMessage()]
    assert len(logged) == 1 and rec in logged[0]
    assert '"clientId": "u1"' in logged[0] and "Wellness exam requested." in logged[0]


async def test_read_only_skips_appointment_request_but_finds_slots(caplog):
    from vetagent.pims.base import AppointmentRequest

    fake = FakeNectarBooking([
        {"startDatetime": "2026-12-22T14:00:00Z", "endDatetime": "2026-12-22T14:30:00Z", "employeeUid": "e1",
         "employee": {"firstName": "Ana", "lastName": "Rivera"}},
    ])
    nv = ro_client(fake)
    start = datetime(2026, 12, 21, tzinfo=timezone.utc)
    slots = await nv.find_open_slots("type1", start, datetime(2026, 12, 31, tzinfo=timezone.utc), 30)
    assert len(slots) == 1
    with caplog.at_level("WARNING", logger="vetagent.pims.nectarvet"):
        rid = await nv.create_appointment_request(AppointmentRequest(
            client_id="u1", patient_id="p1", type_id="type1", type_name="Wellness", start=slots[0].start,
            end=slots[0].end, provider_id="e1", chief_complaint="annual"))
    assert rid.startswith("readonly-")
    assert not any("addOnlineAppointment" in c["query"] for c in fake.calls)
    logged = [r.getMessage() for r in caplog.records if "skipped addOnlineAppointment" in r.getMessage()]
    assert len(logged) == 1 and '"status": "ONLINE_REQUESTED"' in logged[0]


async def test_read_only_without_employee_warns_instead_of_failing(caplog):
    now = datetime.now(timezone.utc)
    comm = Communication(client_id="u1", caller_number="1", started_at=now, ended_at=now, summary="x")
    with caplog.at_level("WARNING", logger="vetagent.pims.nectarvet"):
        rec = await ro_client(FakeNectar(), employee_id="").log_communication(comm)
    assert rec.startswith("readonly-")
    assert any("employee_id is empty" in r.getMessage() for r in caplog.records)


def test_read_only_setting_reaches_client():
    from vetagent.config import Settings
    from vetagent.pims import create_pims

    s = Settings.model_validate({"pims": {"provider": "nectarvet", "nectarvet": {
        "client_id": "i", "client_secret": "s", "clinic_code": "c", "read_only": True}}})
    assert create_pims(s).read_only is True
    assert Settings().pims.nectarvet.read_only is False
