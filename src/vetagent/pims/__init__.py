"""Practice-management system (PIMS) adapters."""

from __future__ import annotations

from ..config import Settings
from .base import AppointmentRequest, Client, Communication, Patient, PimsClient, Slot


def create_pims(settings: Settings) -> PimsClient:
    if settings.pims.provider == "nectarvet":
        from .nectarvet import NectarVetClient

        nv = settings.pims.nectarvet
        return NectarVetClient(
            host=nv.host,
            client_id=nv.client_id,
            client_secret=nv.client_secret,
            clinic_code=nv.clinic_code,
            employee_id=nv.employee_id,
            communication_type=nv.communication_type,
            location=nv.location,
            read_only=nv.read_only,
        )
    from .mock import MockPims

    return MockPims(settings.resolve(settings.pims.mock_data))


__all__ = ["AppointmentRequest", "Client", "Communication", "Patient", "PimsClient", "Slot", "create_pims"]
