import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.consent.models import Consent, ConsentType


class ConsentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, consent: Consent) -> None:
        self._session.add(consent)
        await self._session.flush()

    async def has_active(
        self, client_id: uuid.UUID, consent_type: ConsentType, version: str
    ) -> bool:
        statement = select(Consent.id).where(
            Consent.client_id == client_id,
            Consent.consent_type == consent_type,
            Consent.version == version,
            Consent.revoked_at.is_(None),
        )
        return await self._session.scalar(statement) is not None
