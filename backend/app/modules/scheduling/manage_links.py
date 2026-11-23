"""Private links that let a client manage one appointment without an account."""

import uuid

from app.core.clock import Clock
from app.core.config import Settings
from app.core.security import generate_token, hash_token
from app.modules.scheduling.models import Appointment, BookingToken
from app.modules.scheduling.repository import SchedulingRepository

# The token sits in the fragment, which browsers never send to servers or in a Referer.
MANAGE_PAGE = "randevu"


class ManageLinks:
    def __init__(self, repository: SchedulingRepository, settings: Settings, clock: Clock) -> None:
        self._repository = repository
        self._settings = settings
        self._clock = clock

    async def issue(self, appointment: Appointment) -> str:
        """Create the token of an appointment and return the link that carries it.

        Only its hash is stored, so the link can be sent once and never shown again.
        """
        token = generate_token()
        await self._repository.add(
            BookingToken(
                appointment_id=appointment.id,
                token_hash=hash_token(token),
                expires_at=appointment.ends_at,
            )
        )
        return f"{self._settings.frontend_origin}/{MANAGE_PAGE}#token={token}"

    async def resolve(self, token: str | None) -> uuid.UUID | None:
        """Return the appointment a live token gives access to, or None."""
        if not token:
            return None
        row = await self._repository.get_booking_token(hash_token(token))
        if row is None or row.revoked_at is not None or row.expires_at <= self._clock():
            return None
        return row.appointment_id

    async def revoke(self, appointment_id: uuid.UUID) -> None:
        await self._repository.revoke_booking_token(appointment_id, self._clock())
