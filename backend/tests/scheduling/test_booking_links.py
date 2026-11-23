"""The private link that lets a client see, cancel or move one appointment."""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_token
from app.modules.audit.service import AuditAction
from app.modules.clients.models import Client
from app.modules.scheduling.manage_links import ManageLinks
from app.modules.scheduling.models import (
    Appointment,
    AppointmentStatus,
    BookingChannel,
    BookingToken,
    CancellationReason,
)
from app.modules.scheduling.repository import SchedulingRepository
from app.modules.users.models import BookingMode, PsychologistProfile, User
from tests.conftest import (
    AppointmentFactory,
    ClientRecordFactory,
    FakeClock,
    SettingsFactory,
    audit_entries,
)
from tests.scheduling.conftest import (
    NOW,
    SESSION_START,
    error_code,
    history_of,
    load_appointment,
    local,
)

pytestmark = pytest.mark.usefixtures("fixed_time", "working_hours")

LINK_ACTOR = {"actor": "client", "via": "booking_link"}
TOKEN_HEADER = "X-Booking-Token"

LinkFactory = Callable[..., Awaitable[tuple[Appointment, str]]]


@pytest.fixture
async def client_record(therapist: User, make_client_record: ClientRecordFactory) -> Client:
    return await make_client_record(therapist, email="zeynep@example.com")


@pytest.fixture
def make_link(
    therapist: User,
    client_record: Client,
    make_appointment: AppointmentFactory,
    make_settings: SettingsFactory,
    clock: FakeClock,
    db_session: AsyncSession,
) -> LinkFactory:
    """Book online without the booking rules and issue the link the client would get."""

    async def factory(**fields: Any) -> tuple[Appointment, str]:
        values: dict[str, Any] = {
            "starts_at": SESSION_START,
            "booking_channel": BookingChannel.ONLINE,
            "booked_by_user_id": None,
        }
        appointment = await make_appointment(therapist, client_record, **(values | fields))
        links = ManageLinks(SchedulingRepository(db_session), make_settings(), clock)
        link = await links.issue(appointment)
        await db_session.commit()
        return appointment, link.partition("#token=")[2]

    return factory


@pytest.fixture
async def link(make_link: LinkFactory) -> tuple[Appointment, str]:
    return await make_link()


def headers(token: str) -> dict[str, str]:
    return {TOKEN_HEADER: token}


async def view(api: httpx.AsyncClient, token: str) -> httpx.Response:
    return await api.get("/public/booking", headers=headers(token))


async def cancel(api: httpx.AsyncClient, token: str) -> httpx.Response:
    return await api.post("/public/booking/cancel", headers=headers(token))


async def reschedule(api: httpx.AsyncClient, token: str, starts_at: Any = None) -> httpx.Response:
    when = starts_at if starts_at is not None else local(12)
    return await api.post(
        "/public/booking/reschedule",
        headers=headers(token),
        json={"starts_at": when.isoformat()},
    )


def assert_invalid(response: httpx.Response) -> None:
    assert response.status_code == 404
    assert error_code(response) == "BOOKING_LINK_INVALID"


class TestTheLink:
    async def test_it_lives_in_the_fragment_of_the_manage_page(
        self,
        therapist: User,
        client_record: Client,
        make_appointment: AppointmentFactory,
        make_settings: SettingsFactory,
        clock: FakeClock,
        db_session: AsyncSession,
    ) -> None:
        appointment = await make_appointment(therapist, client_record)
        links = ManageLinks(SchedulingRepository(db_session), make_settings(), clock)

        link = await links.issue(appointment)

        origin, _, token = link.partition("#token=")
        assert origin == "http://localhost:3000/randevu"
        assert len(token) >= 43  # 32 random bytes
        row = await db_session.scalar(select(BookingToken))
        assert row is not None
        assert row.token_hash == hash_token(token)
        assert token not in row.token_hash
        assert row.expires_at == appointment.ends_at


class TestView:
    async def test_it_shows_only_what_the_client_needs(
        self,
        api: httpx.AsyncClient,
        link: tuple[Appointment, str],
        profile: PsychologistProfile,
        db_session: AsyncSession,
    ) -> None:
        appointment, token = link
        profile.title = "Uzm. Psk."
        await db_session.commit()

        response = await view(api, token)

        assert response.status_code == 200
        assert response.json() == {
            "status": "confirmed",
            "starts_at": SESSION_START.isoformat().replace("+00:00", "Z"),
            "ends_at": appointment.ends_at.isoformat().replace("+00:00", "Z"),
            "timezone": "Europe/Istanbul",
            "service_id": str(appointment.service_id),
            "service_name": response.json()["service_name"],
            "delivery_mode": response.json()["delivery_mode"],
            "psychologist_name": "Uzm. Psk. A B",
            "psychologist_slug": profile.slug,
            "can_cancel": True,
            "can_reschedule": True,
        }
        assert "zeynep@example.com" not in response.text
        assert str(appointment.client_id) not in response.text

    async def test_a_link_reaches_only_its_own_appointment(
        self,
        api: httpx.AsyncClient,
        make_link: LinkFactory,
        db_session: AsyncSession,
    ) -> None:
        first, first_token = await make_link()
        second, second_token = await make_link(starts_at=local(14))

        shown = await view(api, first_token)
        await cancel(api, first_token)

        assert shown.json()["starts_at"] == SESSION_START.isoformat().replace("+00:00", "Z")
        assert (await load_appointment(db_session, first.id)).status is (
            AppointmentStatus.CANCELLED
        )
        assert (await load_appointment(db_session, second.id)).status is (
            AppointmentStatus.CONFIRMED
        )
        assert (await view(api, second_token)).json()["status"] == "confirmed"

    @pytest.mark.parametrize("token", ["", "not-a-token", "a" * 43, "a" * 129])
    async def test_an_unknown_or_malformed_token_is_invalid(
        self, api: httpx.AsyncClient, link: tuple[Appointment, str], token: str
    ) -> None:
        response = await view(api, token)

        assert response.status_code in (404, 422)
        if response.status_code == 404:
            assert_invalid(response)

    async def test_a_missing_token_is_invalid(self, api: httpx.AsyncClient) -> None:
        assert_invalid(await api.get("/public/booking"))

    async def test_a_token_in_the_url_is_ignored(
        self, api: httpx.AsyncClient, link: tuple[Appointment, str]
    ) -> None:
        _, token = link

        assert_invalid(await api.get("/public/booking", params={"token": token}))

    async def test_a_link_expires_when_its_appointment_ends(
        self, api: httpx.AsyncClient, link: tuple[Appointment, str], clock: FakeClock
    ) -> None:
        appointment, token = link
        clock.now = appointment.ends_at - timedelta(seconds=1)
        assert (await view(api, token)).status_code == 200

        clock.now = appointment.ends_at

        assert_invalid(await view(api, token))

    async def test_a_cancelled_appointment_stays_visible(
        self, api: httpx.AsyncClient, link: tuple[Appointment, str]
    ) -> None:
        _, token = link
        await cancel(api, token)

        response = await view(api, token)

        assert response.json()["status"] == "cancelled"
        assert response.json()["can_cancel"] is False
        assert response.json()["can_reschedule"] is False

    async def test_inside_the_window_nothing_can_change(
        self, api: httpx.AsyncClient, link: tuple[Appointment, str], clock: FakeClock
    ) -> None:
        appointment, token = link
        clock.now = appointment.starts_at - timedelta(hours=23)

        response = await view(api, token)

        assert (response.json()["can_cancel"], response.json()["can_reschedule"]) == (
            False,
            False,
        )

    async def test_whatsapp_mode_allows_cancelling_but_not_moving(
        self,
        api: httpx.AsyncClient,
        link: tuple[Appointment, str],
        profile: PsychologistProfile,
        db_session: AsyncSession,
    ) -> None:
        _, token = link
        profile.whatsapp_number = "+905321112233"
        profile.booking_mode = BookingMode.WHATSAPP
        await db_session.commit()

        response = await view(api, token)

        assert (response.json()["can_cancel"], response.json()["can_reschedule"]) == (
            True,
            False,
        )


class TestCancel:
    async def test_it_cancels_as_the_client(
        self,
        api: httpx.AsyncClient,
        link: tuple[Appointment, str],
        db_session: AsyncSession,
    ) -> None:
        appointment, token = link

        response = await cancel(api, token)

        assert response.status_code == 200
        assert response.json()["status"] == "cancelled"
        cancelled = await load_appointment(db_session, appointment.id)
        assert cancelled.status is AppointmentStatus.CANCELLED
        assert cancelled.cancelled_by_user_id is None
        assert cancelled.cancellation_reason is CancellationReason.CLIENT_REQUEST
        assert cancelled.cancelled_at == NOW
        latest = (await history_of(db_session, appointment.id))[-1]
        assert latest.changed_by_user_id is None
        assert latest.to_status is AppointmentStatus.CANCELLED
        [entry] = await audit_entries(db_session, AuditAction.APPOINTMENT_STATUS_CHANGED)
        assert entry.actor_user_id is None
        assert entry.event_metadata == {
            "from_status": "confirmed",
            "to_status": "cancelled",
            "reason_category": "client_request",
            **LINK_ACTOR,
        }

    async def test_inside_the_window_it_is_refused(
        self,
        api: httpx.AsyncClient,
        link: tuple[Appointment, str],
        clock: FakeClock,
        db_session: AsyncSession,
    ) -> None:
        appointment, token = link
        clock.now = appointment.starts_at - timedelta(hours=23)

        response = await cancel(api, token)

        assert response.status_code == 409
        assert error_code(response) == "CANCELLATION_WINDOW_CLOSED"
        assert (await load_appointment(db_session, appointment.id)).status is (
            AppointmentStatus.CONFIRMED
        )

    async def test_twice_is_refused(
        self, api: httpx.AsyncClient, link: tuple[Appointment, str]
    ) -> None:
        _, token = link
        await cancel(api, token)

        response = await cancel(api, token)

        assert response.status_code == 409
        assert error_code(response) == "INVALID_STATUS_TRANSITION"

    async def test_an_invalid_link_changes_nothing(
        self,
        api: httpx.AsyncClient,
        link: tuple[Appointment, str],
        db_session: AsyncSession,
    ) -> None:
        appointment, _ = link

        assert_invalid(await cancel(api, "a" * 43))
        assert (await load_appointment(db_session, appointment.id)).status is (
            AppointmentStatus.CONFIRMED
        )

    async def test_it_needs_the_csrf_token(
        self, api: httpx.AsyncClient, link: tuple[Appointment, str]
    ) -> None:
        _, token = link

        response = await api.post(
            "/public/booking/cancel", headers=headers(token) | {"X-CSRF-Token": "forged"}
        )

        assert response.status_code == 403


class TestReschedule:
    async def test_it_moves_the_appointment_and_rotates_the_link(
        self,
        api: httpx.AsyncClient,
        link: tuple[Appointment, str],
        db_session: AsyncSession,
    ) -> None:
        old, token = link

        response = await reschedule(api, token)

        assert response.status_code == 201
        assert response.json()["starts_at"] == local(12).isoformat().replace("+00:00", "Z")
        assert response.json()["status"] == "requested"
        new = await db_session.scalar(
            select(Appointment).where(Appointment.rescheduled_from_id == old.id)
        )
        assert new is not None
        assert new.booking_channel is BookingChannel.ONLINE
        assert new.booked_by_user_id is None
        moved = await load_appointment(db_session, old.id)
        assert moved.cancellation_reason is CancellationReason.RESCHEDULED
        assert moved.cancelled_by_user_id is None
        assert_invalid(await view(api, token))
        new_token = await db_session.scalar(
            select(BookingToken).where(BookingToken.appointment_id == new.id)
        )
        assert new_token is not None
        assert new_token.expires_at == new.ends_at
        [entry] = await audit_entries(db_session, AuditAction.APPOINTMENT_RESCHEDULED)
        assert entry.actor_user_id is None
        assert entry.event_metadata["new_appointment_id"] == str(new.id)
        assert {key: entry.event_metadata[key] for key in LINK_ACTOR} == LINK_ACTOR

    async def test_a_taken_time_changes_nothing(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        client_record: Client,
        link: tuple[Appointment, str],
        make_appointment: AppointmentFactory,
        db_session: AsyncSession,
    ) -> None:
        old, token = link
        await make_appointment(therapist, client_record, starts_at=local(12))

        response = await reschedule(api, token)

        assert response.status_code == 409
        assert error_code(response) == "SLOT_TAKEN"
        assert (await load_appointment(db_session, old.id)).status is AppointmentStatus.CONFIRMED
        assert (await view(api, token)).status_code == 200

    async def test_a_time_outside_working_hours_is_refused(
        self, api: httpx.AsyncClient, link: tuple[Appointment, str]
    ) -> None:
        _, token = link

        response = await reschedule(api, token, local(7))

        assert error_code(response) == "SLOT_UNAVAILABLE"

    async def test_inside_the_window_it_is_refused(
        self, api: httpx.AsyncClient, link: tuple[Appointment, str], clock: FakeClock
    ) -> None:
        appointment, token = link
        clock.now = appointment.starts_at - timedelta(hours=23)

        response = await reschedule(api, token)

        assert error_code(response) == "CANCELLATION_WINDOW_CLOSED"

    async def test_whatsapp_mode_refuses_it(
        self,
        api: httpx.AsyncClient,
        link: tuple[Appointment, str],
        profile: PsychologistProfile,
        db_session: AsyncSession,
    ) -> None:
        _, token = link
        profile.whatsapp_number = "+905321112233"
        profile.booking_mode = BookingMode.WHATSAPP
        await db_session.commit()

        response = await reschedule(api, token)

        assert error_code(response) == "BOOKING_DISABLED"

    async def test_auto_confirmation_confirms_the_new_time(
        self,
        api: httpx.AsyncClient,
        link: tuple[Appointment, str],
        profile: PsychologistProfile,
        db_session: AsyncSession,
    ) -> None:
        _, token = link
        profile.auto_confirm_bookings = True
        await db_session.commit()

        response = await reschedule(api, token)

        assert response.json()["status"] == "confirmed"


async def test_an_address_gets_at_most_thirty_link_requests_an_hour(
    api: httpx.AsyncClient, link: tuple[Appointment, str]
) -> None:
    _, token = link
    for _ in range(30):
        await view(api, token)

    response = await view(api, token)

    assert response.status_code == 429
