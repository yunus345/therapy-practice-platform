"""Booking without an account: requests confirmed by a one-time email code.

A visitor asks for a slot and receives a code by email. Entering it proves that they
control the address; only then do a client record, an appointment and a consent record
appear. No response depends on whether the email already belongs to a client.

This service shares the booking rules and locks of `SchedulingService`, so it uses that
service's internal helpers. Both live in this module.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import Clock
from app.core.config import Settings
from app.core.errors import AppError, ErrorCode, NotFoundError, RateLimitedError
from app.core.security import booking_code_matches, generate_booking_code, hash_booking_code
from app.modules.audit.service import (
    AuditAction,
    AuditService,
    ClientChannel,
    anonymous_client,
    build_audit_service,
)
from app.modules.catalog.service import CatalogService, build_catalog_service
from app.modules.clients.service import ClientService, build_client_service
from app.modules.consent.service import ConsentService, build_consent_service
from app.modules.notifications.service import Email, EmailQueue, EmailTemplate
from app.modules.scheduling.models import (
    Appointment,
    AppointmentStatus,
    BookingChannel,
    BookingRequest,
    BookingRequestStatus,
)
from app.modules.scheduling.repository import SchedulingRepository
from app.modules.scheduling.schemas import CreateBookingRequest
from app.modules.scheduling.service import (
    Performer,
    SchedulingService,
    SlotTakenError,
    SlotUnavailableError,
    _booked_status,
    build_scheduling_service,
)
from app.modules.users.models import ONLINE_MODES, PsychologistProfile
from app.modules.users.service import UserService, build_user_service

BOOKING_REQUEST_ENTITY = "booking_request"
MAX_CODE_ATTEMPTS = 5
MAX_OPEN_REQUESTS_PER_EMAIL = 3
MAX_REQUESTS_PER_EMAIL_PER_HOUR = 5
# Requests that never got booked keep their personal fields this long after expiring.
ANONYMIZE_AFTER = timedelta(hours=24)
ONE_HOUR = timedelta(hours=1)


class BookingDisabledError(AppError):
    status_code = 409
    code = ErrorCode.BOOKING_DISABLED
    message = "This psychologist does not take online bookings."


class KvkkVersionOutdatedError(AppError):
    status_code = 409
    code = ErrorCode.KVKK_VERSION_OUTDATED
    message = "The KVKK disclosure has changed. Read the current version."


class BookingRequestClosedError(AppError):
    status_code = 409
    code = ErrorCode.BOOKING_REQUEST_CLOSED
    message = "This booking request has expired or can no longer be used."
    # A request locked by the last wrong code must stay locked.
    keep_transaction = True


class BookingCodeInvalidError(AppError):
    status_code = 422
    code = ErrorCode.INVALID_CODE
    message = "The code is incorrect."
    # The failed attempt must be counted.
    keep_transaction = True


class SlotLostError(SlotTakenError):
    """The code was right, but the time is no longer free. The request closes for good."""

    keep_transaction = True


class BookingDisabledSinceRequestError(BookingDisabledError):
    keep_transaction = True


@dataclass(frozen=True)
class BookingRequestCreated:
    id: uuid.UUID
    expires_at: datetime


@dataclass(frozen=True)
class BookingConfirmation:
    """What the visitor learns after the code: whether the psychologist still has to confirm."""

    status: AppointmentStatus
    starts_at: datetime
    ends_at: datetime
    timezone: str


class PublicBookingService:
    def __init__(
        self,
        scheduling: SchedulingService,
        repository: SchedulingRepository,
        users: UserService,
        catalog: CatalogService,
        clients: ClientService,
        consents: ConsentService,
        audit: AuditService,
        emails: EmailQueue,
        settings: Settings,
        clock: Clock,
    ) -> None:
        self._scheduling = scheduling
        self._repository = repository
        self._users = users
        self._catalog = catalog
        self._clients = clients
        self._consents = consents
        self._audit = audit
        self._emails = emails
        self._settings = settings
        self._clock = clock

    async def request_booking(
        self, slug: str, request: CreateBookingRequest, *, ip_address: str | None
    ) -> BookingRequestCreated:
        """Check a requested slot and email a code for it. Nothing is booked or held yet."""
        now = self._clock()
        profile = await self._users.get_active_profile_by_slug(slug)
        if profile is None:
            raise NotFoundError
        if profile.booking_mode not in ONLINE_MODES:
            raise BookingDisabledError
        if request.kvkk_disclosure_version != self._settings.kvkk_disclosure_version:
            raise KvkkVersionOutdatedError
        service = await self._catalog.get_offered_service(profile.user_id, request.service_id)
        if service is None:
            raise NotFoundError
        # Without a lock: this only spares the visitor a code for a time that is gone.
        # Verification decides under the lock.
        duration = timedelta(minutes=service.duration_minutes)
        await self._scheduling._ensure_bookable(profile, request.starts_at, duration)

        await self._repository.anonymize_booking_requests(now - ANONYMIZE_AFTER, now)
        await self._ensure_email_allowance(request.email, now)

        request_id = uuid.uuid4()
        code = generate_booking_code()
        ttl = self._settings.booking_code_ttl_minutes
        row = BookingRequest(
            id=request_id,
            psychologist_id=profile.user_id,
            service_id=service.id,
            starts_at=request.starts_at,
            first_name=request.first_name,
            last_name=request.last_name,
            email=request.email,
            phone=request.phone,
            kvkk_disclosure_version=request.kvkk_disclosure_version,
            code_hash=self._hash(request_id, code),
            expires_at=now + timedelta(minutes=ttl),
            ip_address=ip_address,
            created_at=now,
            updated_at=now,
        )
        await self._repository.add(row)
        await self._audit.record(
            AuditAction.BOOKING_REQUESTED,
            actor_user_id=None,
            entity_type=BOOKING_REQUEST_ENTITY,
            entity_id=request_id,
            ip_address=ip_address,
            metadata=anonymous_client(ClientChannel.BOOKING_REQUEST),
        )
        self._emails.enqueue(
            Email(
                to=request.email,
                template=EmailTemplate.BOOKING_CODE,
                values={"code": code, "minutes": str(ttl)},
            )
        )
        return BookingRequestCreated(id=request_id, expires_at=row.expires_at)

    async def verify(
        self, request_id: uuid.UUID, code: str, *, ip_address: str | None
    ) -> BookingConfirmation:
        """Book the requested slot once the code matches.

        In one transaction: find or create the client, insert the appointment with its
        history, acknowledge the KVKK disclosure and close the request.
        """
        now = self._clock()
        row = await self._repository.lock_booking_request(request_id)
        if row is None:
            raise NotFoundError
        if row.status is not BookingRequestStatus.PENDING or row.expires_at <= now:
            raise BookingRequestClosedError
        if not booking_code_matches(self._secret(), str(row.id), code, row.code_hash):
            await self._count_failed_attempt(row, ip_address)

        profile = await self._lock_profile(row)
        service = await self._catalog.get_offered_service(profile.user_id, row.service_id)
        if service is None:
            await self._close(row, BookingRequestStatus.SLOT_LOST)
            raise SlotLostError
        duration = timedelta(minutes=service.duration_minutes)
        try:
            await self._scheduling._ensure_bookable(profile, row.starts_at, duration)
        except (SlotTakenError, SlotUnavailableError) as error:
            await self._close(row, BookingRequestStatus.SLOT_LOST)
            raise SlotLostError from error

        assert row.first_name and row.last_name and row.email and row.phone  # noqa: S101
        match = await self._clients.find_or_create_for_booking(
            profile.user_id,
            first_name=row.first_name,
            last_name=row.last_name,
            email=row.email,
            phone=row.phone,
            ip_address=ip_address,
        )
        performer = Performer(None, ClientChannel.BOOKING_REQUEST)
        appointment = Appointment(
            psychologist_id=profile.user_id,
            client_id=match.client.id,
            service_id=service.id,
            starts_at=row.starts_at,
            ends_at=row.starts_at + duration,
            status=_booked_status(profile),
            price_amount=service.price_amount,
            currency=service.currency,
            booking_channel=BookingChannel.ONLINE,
            booked_by_user_id=None,
        )
        # A staff booking that wins the race here rolls the whole verification back.
        await self._scheduling._place(appointment, performer)
        await self._scheduling._record_creation(appointment, performer, ip_address)
        await self._consents.ensure_kvkk_disclosure(
            match.client.id, row.kvkk_disclosure_version, ip_address
        )

        row.status = BookingRequestStatus.BOOKED
        row.verified_at = now
        row.appointment_id = appointment.id
        row.client_id = match.client.id
        row.needs_review = match.needs_review
        row.details_differ = match.details_differ
        await self._repository.flush()
        return BookingConfirmation(
            status=appointment.status,
            starts_at=appointment.starts_at,
            ends_at=appointment.ends_at,
            timezone=profile.timezone,
        )

    async def _ensure_email_allowance(self, email: str, now: datetime) -> None:
        """Limit codes per address, in the database, so that every process shares the count."""
        open_requests = await self._repository.count_open_booking_requests(email, now)
        recent = await self._repository.count_booking_requests_since(email, now - ONE_HOUR)
        if open_requests >= MAX_OPEN_REQUESTS_PER_EMAIL or (
            recent >= MAX_REQUESTS_PER_EMAIL_PER_HOUR
        ):
            raise RateLimitedError

    async def _count_failed_attempt(self, row: BookingRequest, ip_address: str | None) -> None:
        row.failed_attempts += 1
        locked = row.failed_attempts >= MAX_CODE_ATTEMPTS
        if locked:
            row.status = BookingRequestStatus.LOCKED
        await self._repository.flush()
        await self._audit.record(
            AuditAction.BOOKING_CODE_FAILED,
            actor_user_id=None,
            entity_type=BOOKING_REQUEST_ENTITY,
            entity_id=row.id,
            ip_address=ip_address,
            metadata={
                "failed_attempts": str(row.failed_attempts),
                **anonymous_client(ClientChannel.BOOKING_REQUEST),
            },
        )
        if locked:
            raise BookingRequestClosedError
        raise BookingCodeInvalidError(
            details={"attempts_left": MAX_CODE_ATTEMPTS - row.failed_attempts}
        )

    async def _lock_profile(self, row: BookingRequest) -> PsychologistProfile:
        """Lock the schedule, after checking that the psychologist still takes online bookings."""
        profile = await self._users.get_profile(row.psychologist_id)
        active = profile and await self._users.get_active_profile_by_slug(profile.slug)
        if not active:
            await self._close(row, BookingRequestStatus.SLOT_LOST)
            raise SlotLostError
        locked = await self._scheduling._lock_for_booking(active)
        if locked.booking_mode not in ONLINE_MODES:
            await self._close(row, BookingRequestStatus.SLOT_LOST)
            raise BookingDisabledSinceRequestError
        return locked

    async def _close(self, row: BookingRequest, status: BookingRequestStatus) -> None:
        row.status = status
        await self._repository.flush()

    def _secret(self) -> str:
        return self._settings.booking_code_secret.get_secret_value()

    def _hash(self, request_id: uuid.UUID, code: str) -> str:
        return hash_booking_code(self._secret(), str(request_id), code)


def build_public_booking_service(
    session: AsyncSession, emails: EmailQueue, settings: Settings, clock: Clock
) -> PublicBookingService:
    return PublicBookingService(
        build_scheduling_service(session, settings, clock),
        SchedulingRepository(session),
        build_user_service(session, clock),
        build_catalog_service(session, clock),
        build_client_service(session, settings, clock),
        build_consent_service(session),
        build_audit_service(session),
        emails,
        settings,
        clock,
    )
