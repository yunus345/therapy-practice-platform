"""Booking without an account: a request, a code by email, and the booking it confirms."""

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.service import AuditAction
from app.modules.catalog.models import Service
from app.modules.clients.models import Client, PsychologistClient
from app.modules.consent.models import Consent
from app.modules.notifications.service import EmailTemplate
from app.modules.scheduling.models import (
    Appointment,
    AppointmentStatus,
    AvailabilityRule,
    BookingChannel,
    BookingRequest,
    BookingRequestStatus,
    BookingToken,
)
from app.modules.users.models import BookingMode, PsychologistProfile, User, UserRole
from tests.conftest import (
    UNKNOWN_ID,
    AppointmentFactory,
    ClientFactory,
    ClientRecordFactory,
    FakeClock,
    FakeMailer,
    ServiceFactory,
    UserFactory,
    audit_entries,
)
from tests.scheduling.conftest import NOW, SESSION_START, error_code, history_of, local

pytestmark = pytest.mark.usefixtures("fixed_time", "working_hours")

EMAIL = "zeynep@example.com"
CLIENT_ACTOR = {"actor": "client", "via": "booking_request"}


def request_body(service: Service, **fields: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "service_id": str(service.id),
        "starts_at": SESSION_START.isoformat(),
        "first_name": "Zeynep",
        "last_name": "Kaya",
        "email": EMAIL,
        "phone": "+90 532 987 65 43",
        "kvkk_disclosure_version": "1.0",
        "kvkk_acknowledged": True,
    }
    return values | fields


async def request_booking(
    api: httpx.AsyncClient, profile: PsychologistProfile, service: Service, **fields: Any
) -> httpx.Response:
    return await api.post(
        f"/public/psychologists/{profile.slug}/booking-requests",
        json=request_body(service, **fields),
    )


def sent_code(mailer: FakeMailer, to: str = EMAIL) -> str:
    email = next(email for email in reversed(mailer.sent) if email.to == to)
    assert email.template is EmailTemplate.BOOKING_CODE
    return email.values["code"]


def wrong(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


async def verify(api: httpx.AsyncClient, request_id: str, code: str) -> httpx.Response:
    return await api.post(f"/public/booking-requests/{request_id}/verify", json={"code": code})


async def load_request(session: AsyncSession, request_id: str) -> BookingRequest:
    row = await session.get(BookingRequest, uuid.UUID(request_id), populate_existing=True)
    assert row is not None
    return row


async def requested(
    api: httpx.AsyncClient,
    profile: PsychologistProfile,
    service: Service,
    mailer: FakeMailer,
    **fields: Any,
) -> tuple[str, str]:
    """Make a request and return its id and the code that was emailed."""
    response = await request_booking(api, profile, service, **fields)
    assert response.status_code == 202, response.text
    return response.json()["id"], sent_code(mailer, fields.get("email", EMAIL))


async def booked(
    api: httpx.AsyncClient,
    profile: PsychologistProfile,
    service: Service,
    mailer: FakeMailer,
    session: AsyncSession,
    **fields: Any,
) -> BookingRequest:
    request_id, code = await requested(api, profile, service, mailer, **fields)
    response = await verify(api, request_id, code)
    assert response.status_code == 200, response.text
    return await load_request(session, request_id)


async def clients_with_email(session: AsyncSession, email: str = EMAIL) -> list[Client]:
    result = await session.scalars(
        select(Client).where(Client.email == email).execution_options(populate_existing=True)
    )
    return list(result.all())


class TestRequest:
    async def test_it_stores_a_pending_request_and_emails_a_code(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        response = await request_booking(api, profile, service)

        assert response.status_code == 202
        body = response.json()
        assert set(body) == {"id", "expires_at"}
        row = await load_request(db_session, body["id"])
        assert row.expires_at == NOW + timedelta(minutes=15)
        assert row.status is BookingRequestStatus.PENDING
        assert (row.first_name, row.last_name, row.email) == ("Zeynep", "Kaya", EMAIL)
        assert row.starts_at == SESSION_START
        assert row.kvkk_disclosure_version == "1.0"
        code = sent_code(mailer)
        assert len(code) == 6 and code.isdigit()
        assert code not in row.code_hash
        [email] = mailer.sent
        assert email.values["minutes"] == "15"
        # Nothing is booked before the code.
        assert (await db_session.scalars(select(Appointment))).all() == []
        assert await clients_with_email(db_session) == []

    async def test_it_audits_the_request_as_a_client_without_an_account(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        db_session: AsyncSession,
    ) -> None:
        response = await request_booking(api, profile, service)

        [entry] = await audit_entries(db_session, AuditAction.BOOKING_REQUESTED)
        assert entry.actor_user_id is None
        assert str(entry.entity_id) == response.json()["id"]
        assert entry.event_metadata == CLIENT_ACTOR
        assert EMAIL not in str(entry.event_metadata)

    async def test_the_answer_does_not_reveal_an_existing_client(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        make_client_record: ClientRecordFactory,
        mailer: FakeMailer,
    ) -> None:
        await make_client_record(therapist, email="known@example.com")

        known = await request_booking(api, profile, service, email="known@example.com")
        unknown = await request_booking(api, profile, service, email="new@example.com")

        assert known.status_code == unknown.status_code == 202
        assert set(known.json()) == set(unknown.json())
        assert [email.template for email in mailer.sent] == [EmailTemplate.BOOKING_CODE] * 2

    async def test_an_unknown_psychologist_is_not_found(
        self, api: httpx.AsyncClient, service: Service
    ) -> None:
        response = await api.post(
            "/public/psychologists/nobody/booking-requests", json=request_body(service)
        )

        assert response.status_code == 404

    async def test_whatsapp_mode_refuses_online_requests(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        profile.whatsapp_number = "+905321112233"
        profile.booking_mode = BookingMode.WHATSAPP
        await db_session.commit()

        response = await request_booking(api, profile, service)

        assert response.status_code == 409
        assert error_code(response) == "BOOKING_DISABLED"
        assert mailer.sent == []

    async def test_both_modes_take_online_requests(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        db_session: AsyncSession,
    ) -> None:
        profile.whatsapp_number = "+905321112233"
        profile.booking_mode = BookingMode.BOTH
        await db_session.commit()

        response = await request_booking(api, profile, service)

        assert response.status_code == 202

    async def test_an_outdated_kvkk_version_is_refused(
        self, api: httpx.AsyncClient, profile: PsychologistProfile, service: Service
    ) -> None:
        response = await request_booking(api, profile, service, kvkk_disclosure_version="0.9")

        assert response.status_code == 409
        assert error_code(response) == "KVKK_VERSION_OUTDATED"

    @pytest.mark.parametrize("given", [False, 1, "true", None])
    async def test_the_kvkk_acknowledgement_must_be_true(
        self, api: httpx.AsyncClient, profile: PsychologistProfile, service: Service, given: Any
    ) -> None:
        response = await request_booking(api, profile, service, kvkk_acknowledged=given)

        assert response.status_code == 422

    @pytest.mark.parametrize(
        "field", ["first_name", "last_name", "email", "phone", "service_id", "starts_at"]
    )
    async def test_every_field_is_required(
        self, api: httpx.AsyncClient, profile: PsychologistProfile, service: Service, field: str
    ) -> None:
        body = request_body(service)
        del body[field]

        response = await api.post(
            f"/public/psychologists/{profile.slug}/booking-requests", json=body
        )

        assert response.status_code == 422

    async def test_a_time_outside_working_hours_is_refused(
        self, api: httpx.AsyncClient, profile: PsychologistProfile, service: Service
    ) -> None:
        response = await request_booking(api, profile, service, starts_at=local(7).isoformat())

        assert response.status_code == 409
        assert error_code(response) == "SLOT_UNAVAILABLE"

    async def test_a_taken_time_is_refused(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        make_client_record: ClientRecordFactory,
        make_appointment: AppointmentFactory,
    ) -> None:
        other = await make_client_record(therapist)
        await make_appointment(therapist, other, starts_at=SESSION_START)

        response = await request_booking(api, profile, service)

        assert response.status_code == 409
        assert error_code(response) == "SLOT_TAKEN"

    async def test_a_service_the_psychologist_does_not_offer_is_not_found(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        make_service: ServiceFactory,
    ) -> None:
        other = await make_service(name="Other")

        response = await request_booking(api, profile, service, service_id=str(other.id))

        assert response.status_code == 404


class TestEmailLimits:
    async def test_an_email_has_at_most_three_open_requests(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        clock: FakeClock,
    ) -> None:
        for _ in range(3):
            assert (await request_booking(api, profile, service)).status_code == 202

        refused = await request_booking(api, profile, service)
        clock.advance(minutes=15)
        allowed = await request_booking(api, profile, service)

        assert refused.status_code == 429
        assert allowed.status_code == 202
        assert len(mailer.sent) == 4

    async def test_an_email_gets_at_most_five_codes_an_hour(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        clock: FakeClock,
    ) -> None:
        for _ in range(5):
            assert (await request_booking(api, profile, service)).status_code == 202
            clock.advance(minutes=11)  # Each expires before the next, so none stays open.

        refused = await request_booking(api, profile, service)
        clock.advance(minutes=6)
        allowed = await request_booking(api, profile, service)

        assert refused.status_code == 429
        assert allowed.status_code == 202

    async def test_the_limits_count_per_email(
        self, api: httpx.AsyncClient, profile: PsychologistProfile, service: Service
    ) -> None:
        for _ in range(3):
            await request_booking(api, profile, service)

        response = await request_booking(api, profile, service, email="someone@example.com")

        assert response.status_code == 202

    async def test_an_address_gets_at_most_ten_requests_an_hour(
        self, api: httpx.AsyncClient, profile: PsychologistProfile, service: Service
    ) -> None:
        for number in range(10):
            response = await request_booking(api, profile, service, email=f"a{number}@example.com")
            assert response.status_code == 202

        response = await request_booking(api, profile, service, email="b@example.com")

        assert response.status_code == 429


class TestAnonymization:
    async def test_unbooked_requests_lose_personal_fields_a_day_after_expiry(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        clock: FakeClock,
        db_session: AsyncSession,
    ) -> None:
        old_id, _ = await requested(api, profile, service, mailer)
        clock.advance(hours=24, minutes=16)

        await request_booking(api, profile, service, email="next@example.com")

        old = await load_request(db_session, old_id)
        assert old.anonymized_at == clock.now
        assert old.status is BookingRequestStatus.EXPIRED
        assert (old.first_name, old.last_name, old.email, old.phone, old.ip_address) == (
            None,
            None,
            None,
            None,
            None,
        )
        # What the flow analysis needs stays.
        assert (old.psychologist_id, old.service_id, old.starts_at) == (
            profile.user_id,
            service.id,
            SESSION_START,
        )

    async def test_a_request_expired_less_than_a_day_ago_keeps_its_fields(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        clock: FakeClock,
        db_session: AsyncSession,
    ) -> None:
        old_id, _ = await requested(api, profile, service, mailer)
        clock.advance(hours=24)

        await request_booking(api, profile, service, email="next@example.com")

        assert (await load_request(db_session, old_id)).email == EMAIL

    async def test_booked_requests_are_kept(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        clock: FakeClock,
        db_session: AsyncSession,
    ) -> None:
        row = await booked(api, profile, service, mailer, db_session)
        clock.advance(days=2)

        await request_booking(
            api, profile, service, email="next@example.com", starts_at=local(12).isoformat()
        )

        kept = await load_request(db_session, str(row.id))
        assert kept.anonymized_at is None
        assert kept.email == EMAIL

    async def test_locked_requests_are_anonymized_too(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        clock: FakeClock,
        db_session: AsyncSession,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)
        for _ in range(5):
            await verify(api, request_id, wrong(code))
        clock.advance(days=2)

        await request_booking(api, profile, service, email="next@example.com")

        row = await load_request(db_session, request_id)
        assert row.status is BookingRequestStatus.LOCKED
        assert row.email is None


class TestVerify:
    async def test_the_code_books_the_slot_for_a_new_client(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)

        response = await verify(api, request_id, code)

        assert response.status_code == 200
        assert response.json() == {
            "status": "requested",
            "starts_at": SESSION_START.isoformat().replace("+00:00", "Z"),
            "ends_at": (SESSION_START + timedelta(minutes=50)).isoformat().replace("+00:00", "Z"),
            "timezone": "Europe/Istanbul",
        }
        [client] = await clients_with_email(db_session)
        assert (client.first_name, client.last_name, client.phone) == (
            "Zeynep",
            "Kaya",
            "+90 532 987 65 43",
        )
        assert client.created_by_user_id is None
        assert client.user_id is None
        assert client.email_notifications is True
        appointment = await db_session.scalar(select(Appointment))
        assert appointment is not None
        assert appointment.client_id == client.id
        assert appointment.psychologist_id == therapist.id
        assert appointment.booking_channel is BookingChannel.ONLINE
        assert appointment.booked_by_user_id is None
        assert appointment.status is AppointmentStatus.REQUESTED
        relationship = await db_session.scalar(
            select(PsychologistClient).where(PsychologistClient.client_id == client.id)
        )
        assert relationship is not None and relationship.psychologist_id == therapist.id
        [history] = await history_of(db_session, appointment.id)
        assert history.changed_by_user_id is None
        row = await load_request(db_session, request_id)
        assert row.status is BookingRequestStatus.BOOKED
        assert row.verified_at == NOW
        assert (row.appointment_id, row.client_id) == (appointment.id, client.id)
        assert (row.needs_review, row.details_differ) == (False, False)
        token = await db_session.scalar(
            select(BookingToken).where(BookingToken.appointment_id == appointment.id)
        )
        assert token is not None
        assert token.expires_at == appointment.ends_at

    async def test_auto_confirmation_books_a_confirmed_appointment(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        profile.auto_confirm_bookings = True
        await db_session.commit()
        request_id, code = await requested(api, profile, service, mailer)

        response = await verify(api, request_id, code)

        assert response.json()["status"] == "confirmed"

    async def test_it_records_the_kvkk_acknowledgement_of_the_version_shown(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        row = await booked(api, profile, service, mailer, db_session)

        [consent] = (await db_session.scalars(select(Consent))).all()
        assert consent.client_id == row.client_id
        assert consent.version == "1.0"
        assert consent.recorded_by_user_id is None
        assert consent.ip_address is not None

    async def test_it_audits_the_client_and_the_appointment_as_the_client(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        row = await booked(api, profile, service, mailer, db_session)

        [created] = await audit_entries(db_session, AuditAction.CLIENT_CREATED)
        [appointment] = await audit_entries(db_session, AuditAction.APPOINTMENT_CREATED)
        assert created.actor_user_id is None
        assert created.entity_id == row.client_id
        assert created.event_metadata == CLIENT_ACTOR
        assert appointment.actor_user_id is None
        assert appointment.entity_id == row.appointment_id
        assert appointment.event_metadata == {
            "status": "requested",
            "booking_channel": "online",
            **CLIENT_ACTOR,
        }

    async def test_an_existing_client_is_matched_by_email_and_kept_as_it_is(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        make_client_record: ClientRecordFactory,
        db_session: AsyncSession,
    ) -> None:
        existing = await make_client_record(therapist, email="Zeynep@Example.com")

        row = await booked(api, profile, service, mailer, db_session, first_name="Zeyno")

        assert row.client_id == existing.id
        assert row.details_differ is True
        assert row.needs_review is False
        assert row.first_name == "Zeyno"
        await db_session.refresh(existing)
        assert existing.first_name == "Ada"
        assert len(await clients_with_email(db_session, "Zeynep@Example.com")) == 1

    async def test_the_same_details_in_other_spelling_do_not_count_as_different(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        make_client_record: ClientRecordFactory,
        db_session: AsyncSession,
    ) -> None:
        await make_client_record(
            therapist, first_name="Zeynep", last_name="Kaya", email=EMAIL, phone="+905329876543"
        )

        row = await booked(api, profile, service, mailer, db_session, first_name=" zeynep ")

        assert row.details_differ is False

    async def test_with_several_matches_the_newest_is_used_for_review(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        make_client_record: ClientRecordFactory,
        clock: FakeClock,
        db_session: AsyncSession,
    ) -> None:
        older = await make_client_record(therapist, email=EMAIL)
        newer = await make_client_record(therapist, email=EMAIL)
        older.created_at = NOW - timedelta(days=30)
        await db_session.commit()

        row = await booked(api, profile, service, mailer, db_session)

        assert row.client_id == newer.id
        assert row.needs_review is True

    async def test_a_client_of_a_colleague_is_never_matched(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        make_user: UserFactory,
        make_client_record: ClientRecordFactory,
        db_session: AsyncSession,
    ) -> None:
        colleague = await make_user(UserRole.PSYCHOLOGIST)
        theirs = await make_client_record(colleague, email=EMAIL)

        row = await booked(api, profile, service, mailer, db_session)

        assert row.client_id != theirs.id
        assert len(await clients_with_email(db_session)) == 2

    async def test_a_soft_deleted_client_is_not_matched(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        make_client_record: ClientRecordFactory,
        db_session: AsyncSession,
    ) -> None:
        deleted = await make_client_record(therapist, email=EMAIL, deleted_at=NOW)

        row = await booked(api, profile, service, mailer, db_session)

        assert row.client_id != deleted.id

    async def test_an_existing_acknowledgement_is_not_recorded_twice(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        await booked(api, profile, service, mailer, db_session)

        await booked(api, profile, service, mailer, db_session, starts_at=local(12).isoformat())

        assert len((await db_session.scalars(select(Consent))).all()) == 1

    async def test_the_answer_does_not_reveal_an_existing_client(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        make_client_record: ClientRecordFactory,
    ) -> None:
        await make_client_record(therapist, email="known@example.com")
        known_id, known_code = await requested(
            api, profile, service, mailer, email="known@example.com"
        )
        new_id, new_code = await requested(
            api, profile, service, mailer, email="new@example.com", starts_at=local(12).isoformat()
        )

        known = await verify(api, known_id, known_code)
        new = await verify(api, new_id, new_code)

        assert known.status_code == new.status_code == 200
        assert set(known.json()) == set(new.json())
        assert known.json()["status"] == new.json()["status"]


class TestWrongCodes:
    async def test_a_wrong_code_is_counted_and_books_nothing(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)

        response = await verify(api, request_id, wrong(code))

        assert response.status_code == 422
        assert error_code(response) == "INVALID_CODE"
        assert response.json()["error"]["details"] == {"attempts_left": 4}
        assert (await load_request(db_session, request_id)).failed_attempts == 1
        assert (await db_session.scalars(select(Appointment))).all() == []
        [entry] = await audit_entries(db_session, AuditAction.BOOKING_CODE_FAILED)
        assert entry.event_metadata == {"failed_attempts": "1", **CLIENT_ACTOR}

    async def test_the_fifth_wrong_code_locks_the_request(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)
        for _ in range(4):
            await verify(api, request_id, wrong(code))

        fifth = await verify(api, request_id, wrong(code))
        right = await verify(api, request_id, code)

        assert error_code(fifth) == "BOOKING_REQUEST_CLOSED"
        assert error_code(right) == "BOOKING_REQUEST_CLOSED"
        assert (await load_request(db_session, request_id)).status is BookingRequestStatus.LOCKED

    async def test_the_right_code_still_works_after_a_few_wrong_ones(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)
        for _ in range(4):
            await verify(api, request_id, wrong(code))

        response = await verify(api, request_id, code)

        assert response.status_code == 200

    async def test_an_expired_request_is_closed(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        clock: FakeClock,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)
        clock.advance(minutes=15)

        response = await verify(api, request_id, code)

        assert response.status_code == 409
        assert error_code(response) == "BOOKING_REQUEST_CLOSED"

    async def test_a_used_request_cannot_book_again(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)
        await verify(api, request_id, code)

        again = await verify(api, request_id, code)

        assert error_code(again) == "BOOKING_REQUEST_CLOSED"
        assert len((await db_session.scalars(select(Appointment))).all()) == 1

    async def test_a_code_works_only_for_its_own_request(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
    ) -> None:
        first_id, _ = await requested(api, profile, service, mailer)
        _, second_code = await requested(
            api, profile, service, mailer, starts_at=local(12).isoformat()
        )

        response = await verify(api, first_id, second_code)

        assert error_code(response) == "INVALID_CODE"

    async def test_an_unknown_request_is_not_found(self, api: httpx.AsyncClient) -> None:
        response = await verify(api, str(UNKNOWN_ID), "123456")

        assert response.status_code == 404

    @pytest.mark.parametrize("code", ["12345", "1234567", "12345a", " 123456"])
    async def test_a_code_must_be_six_digits(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        code: str,
        db_session: AsyncSession,
    ) -> None:
        request_id, _ = await requested(api, profile, service, mailer)

        response = await verify(api, request_id, code)

        assert response.status_code == 422
        assert error_code(response) == "VALIDATION_ERROR"
        assert (await load_request(db_session, request_id)).failed_attempts == 0

    async def test_an_address_gets_at_most_twenty_verifications_an_hour(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
    ) -> None:
        for _ in range(20):
            await verify(api, str(UNKNOWN_ID), "123456")

        response = await verify(api, str(UNKNOWN_ID), "123456")

        assert response.status_code == 429


class TestChangesWhileWaiting:
    async def test_a_slot_taken_meanwhile_closes_the_request(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        make_client_record: ClientRecordFactory,
        make_appointment: AppointmentFactory,
        db_session: AsyncSession,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)
        other = await make_client_record(therapist)
        await make_appointment(therapist, other, starts_at=SESSION_START)

        response = await verify(api, request_id, code)
        again = await verify(api, request_id, code)

        assert response.status_code == 409
        assert error_code(response) == "SLOT_TAKEN"
        assert error_code(again) == "BOOKING_REQUEST_CLOSED"
        row = await load_request(db_session, request_id)
        assert row.status is BookingRequestStatus.SLOT_LOST
        assert await clients_with_email(db_session) == []

    async def test_working_hours_removed_meanwhile_close_the_request(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        working_hours: AvailabilityRule,
        db_session: AsyncSession,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)
        await db_session.delete(working_hours)
        await db_session.commit()

        response = await verify(api, request_id, code)

        assert error_code(response) == "SLOT_TAKEN"
        row = await load_request(db_session, request_id)
        assert row.status is BookingRequestStatus.SLOT_LOST

    async def test_switching_to_whatsapp_meanwhile_closes_the_request(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)
        profile.whatsapp_number = "+905321112233"
        profile.booking_mode = BookingMode.WHATSAPP
        await db_session.commit()

        response = await verify(api, request_id, code)

        assert error_code(response) == "BOOKING_DISABLED"
        row = await load_request(db_session, request_id)
        assert row.status is BookingRequestStatus.SLOT_LOST

    async def test_a_deactivated_psychologist_closes_the_request(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        request_id, code = await requested(api, profile, service, mailer)
        therapist.is_active = False
        await db_session.commit()

        response = await verify(api, request_id, code)

        assert error_code(response) == "SLOT_TAKEN"


class TestNoAccountNeeded:
    async def test_it_needs_no_session(
        self,
        new_client: ClientFactory,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
    ) -> None:
        visitor = await new_client()

        request_id, code = await requested(visitor, profile, service, mailer)
        response = await verify(visitor, request_id, code)

        assert response.status_code == 200
        assert "seans_session" not in visitor.cookies

    async def test_it_still_needs_the_csrf_token(
        self, api: httpx.AsyncClient, profile: PsychologistProfile, service: Service
    ) -> None:
        response = await api.post(
            f"/public/psychologists/{profile.slug}/booking-requests",
            json=request_body(service),
            headers={"X-CSRF-Token": "forged"},
        )

        assert response.status_code == 403
