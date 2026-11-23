import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.consent.models import Consent, ConsentType
from app.modules.consent.repository import ConsentRepository


class ConsentService:
    def __init__(self, repository: ConsentRepository) -> None:
        self._repository = repository

    async def record_kvkk_disclosure(
        self,
        client_id: uuid.UUID,
        version: str,
        ip_address: str | None = None,
        recorded_by_user_id: uuid.UUID | None = None,
    ) -> None:
        await self._repository.add(
            Consent(
                client_id=client_id,
                consent_type=ConsentType.KVKK_DISCLOSURE,
                version=version,
                ip_address=ip_address,
                recorded_by_user_id=recorded_by_user_id,
            )
        )

    async def ensure_kvkk_disclosure(
        self, client_id: uuid.UUID, version: str, ip_address: str | None
    ) -> None:
        """Record an acknowledgement from the client, unless this version already has one."""
        if not await self._repository.has_active(client_id, ConsentType.KVKK_DISCLOSURE, version):
            await self.record_kvkk_disclosure(client_id, version, ip_address=ip_address)


def build_consent_service(session: AsyncSession) -> ConsentService:
    return ConsentService(ConsentRepository(session))
