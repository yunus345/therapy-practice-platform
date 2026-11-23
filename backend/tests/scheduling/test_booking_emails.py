"""Who gets which email when a booking is made, changed or answered."""

from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import Service
from app.modules.clients.models import Client
from app.modules.notifications.service import TEMPLATE_DIR, Email, EmailTemplate, render
from app.modules.scheduling.models import Appointment, AppointmentStatus
from app.modules.users.models import PsychologistProfile, User
from tests.conftest import AppointmentFactory, ClientRecordFactory, FakeMailer
from tests.notifications.test_emails import placeholders
from tests.scheduling.conftest import SESSION_START, local
from tests.scheduling.test_booking_requests import EMAIL, request_booking, sent_code, verify

pytestmark = pytest.mark.usefixtures("fixed_time", "working_hours")

PANEL = "http://localhost:3000/panel"
WHEN = "8 Aral\u0131k 2026 Sal\u0131, 10:00"


def emails_to(mailer: FakeMailer, to: str) -> list[Email]:
    return [email for email in mailer.sent if email.to == to]


def templates(mailer: FakeMailer, to: str) -> list[EmailTemplate]:
    return [email.template for email in emails_to(mailer, to)]


def token_of(email: Email) -> str:
    assert email.link is not None
    origin, _, token = email.link.partition("#token=")
    assert origin == "http://localhost:3000/randevu"
    return token


async def book_online(
    api: httpx.AsyncClient,
    profile: PsychologistProfile,
    service: Service,
    mailer: FakeMailer,
    **fields: Any,
) -> None:
    response = await request_booking(api, profile, service, **fields)
    await verify(api, response.json()["id"], sent_code(mailer, fields.get("email", EMAIL)))


@pytest.fixture(autouse=True)
def every_email_renders(mailer: FakeMailer) -> Any:
    """After each test, every email sent must fill all of its placeholders."""
    yield
    for email in mailer.sent:
        render(email)


class TestOnlineBooking:
    async def test_a_request_answers_the_client_with_the_link_and_tells_the_psychologist(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
    ) -> None:
        await book_online(api, profile, service, mailer)

        code, received = emails_to(mailer, EMAIL)
        assert code.template is EmailTemplate.BOOKING_CODE
        assert received.template is EmailTemplate.BOOKING_RECEIVED
        assert received.values["when"] == WHEN
        assert received.values["psychologist_name"] == "A B"
        assert received.values["service_name"] == "Individual Therapy"
        shown = await api.get("/public/booking", headers={"X-Booking-Token": token_of(received)})
        assert shown.status_code == 200
        [notice] = emails_to(mailer, therapist.email)
        assert notice.template is EmailTemplate.STAFF_NEW_REQUEST
        assert notice.link == PANEL
        assert notice.values["client_name"] == "Zeynep Kaya"

    async def test_an_auto_confirmed_booking_says_confirmed(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        profile.auto_confirm_bookings = True
        await db_session.commit()

        await book_online(api, profile, service, mailer)

        assert templates(mailer, EMAIL)[-1] is EmailTemplate.BOOKING_CONFIRMED
        assert templates(mailer, therapist.email) == [EmailTemplate.STAFF_NEW_BOOKING]

    async def test_the_answer_goes_to_the_verified_address_whatever_the_preference(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        make_client_record: ClientRecordFactory,
    ) -> None:
        await make_client_record(therapist, email=EMAIL, email_notifications=False)

        await book_online(api, profile, service, mailer)

        assert templates(mailer, EMAIL)[-1] is EmailTemplate.BOOKING_RECEIVED

    async def test_a_rejected_code_sends_nothing_more(
        self,
        api: httpx.AsyncClient,
        therapist: User,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
    ) -> None:
        response = await request_booking(api, profile, service)
        code = sent_code(mailer)

        await verify(api, response.json()["id"], f"{(int(code) + 1) % 1_000_000:06d}")

        assert templates(mailer, EMAIL) == [EmailTemplate.BOOKING_CODE]
        assert emails_to(mailer, therapist.email) == []


class TestLinkActions:
    @pytest.fixture
    async def token(
        self,
        api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
    ) -> str:
        await book_online(api, profile, service, mailer)
        return token_of(emails_to(mailer, EMAIL)[-1])

    async def test_a_cancellation_is_confirmed_to_both(
        self, api: httpx.AsyncClient, therapist: User, token: str, mailer: FakeMailer
    ) -> None:
        mailer.sent.clear()

        await api.post("/public/booking/cancel", headers={"X-Booking-Token": token})

        [to_client] = emails_to(mailer, EMAIL)
        assert to_client.template is EmailTemplate.BOOKING_CANCELLED_BY_CLIENT
        assert to_client.link is None
        assert templates(mailer, therapist.email) == [EmailTemplate.STAFF_BOOKING_CANCELLED]

    async def test_a_move_sends_a_new_link_and_tells_the_psychologist(
        self, api: httpx.AsyncClient, therapist: User, token: str, mailer: FakeMailer
    ) -> None:
        mailer.sent.clear()

        await api.post(
            "/public/booking/reschedule",
            headers={"X-Booking-Token": token},
            json={"starts_at": local(12).isoformat()},
        )

        [to_client] = emails_to(mailer, EMAIL)
        assert to_client.template is EmailTemplate.BOOKING_RESCHEDULED
        assert to_client.values["when"] == WHEN
        assert to_client.values["new_when"] == "8 Aral\u0131k 2026 Sal\u0131, 12:00"
        new_token = token_of(to_client)
        assert new_token != token
        shown = await api.get("/public/booking", headers={"X-Booking-Token": new_token})
        assert shown.json()["starts_at"] == local(12).isoformat().replace("+00:00", "Z")
        [notice] = emails_to(mailer, therapist.email)
        assert notice.template is EmailTemplate.STAFF_BOOKING_RESCHEDULED
        assert notice.link == PANEL


@pytest.fixture
async def record(therapist: User, make_client_record: ClientRecordFactory) -> Client:
    return await make_client_record(therapist, email=EMAIL, email_notifications=True)


class TestStaffActions:
    async def test_a_staff_booking_sends_the_client_a_link(
        self,
        therapist_api: httpx.AsyncClient,
        therapist: User,
        record: Client,
        service: Service,
        mailer: FakeMailer,
    ) -> None:
        response = await therapist_api.post(
            "/staff/appointments",
            json={
                "client_id": str(record.id),
                "service_id": str(service.id),
                "starts_at": SESSION_START.isoformat(),
            },
        )

        assert response.status_code == 201
        [email] = emails_to(mailer, EMAIL)
        assert email.template is EmailTemplate.BOOKING_CONFIRMED
        assert token_of(email)
        assert emails_to(mailer, therapist.email) == []

    async def test_nothing_goes_to_a_client_who_does_not_allow_it(
        self,
        therapist_api: httpx.AsyncClient,
        therapist: User,
        service: Service,
        mailer: FakeMailer,
        make_client_record: ClientRecordFactory,
        db_session: AsyncSession,
    ) -> None:
        quiet = await make_client_record(therapist, email=EMAIL, email_notifications=False)

        await therapist_api.post(
            "/staff/appointments",
            json={
                "client_id": str(quiet.id),
                "service_id": str(service.id),
                "starts_at": SESSION_START.isoformat(),
            },
        )

        assert mailer.sent == []
        assert (await db_session.scalars(select(Appointment))).all() != []

    async def test_nothing_goes_to_a_client_without_an_email(
        self,
        therapist_api: httpx.AsyncClient,
        therapist: User,
        service: Service,
        mailer: FakeMailer,
        make_client_record: ClientRecordFactory,
    ) -> None:
        silent = await make_client_record(therapist, email_notifications=True)

        await therapist_api.post(
            "/staff/appointments",
            json={
                "client_id": str(silent.id),
                "service_id": str(service.id),
                "starts_at": SESSION_START.isoformat(),
            },
        )

        assert mailer.sent == []

    @pytest.mark.parametrize(
        ("start", "target", "template"),
        [
            ("requested", "confirmed", EmailTemplate.BOOKING_APPROVED),
            ("requested", "cancelled", EmailTemplate.BOOKING_DECLINED),
            ("confirmed", "cancelled", EmailTemplate.BOOKING_CANCELLED_BY_PSYCHOLOGIST),
        ],
    )
    async def test_answers_and_cancellations_reach_the_client(
        self,
        therapist_api: httpx.AsyncClient,
        therapist: User,
        record: Client,
        make_appointment: AppointmentFactory,
        mailer: FakeMailer,
        start: str,
        target: str,
        template: EmailTemplate,
    ) -> None:
        appointment = await make_appointment(
            therapist, record, starts_at=SESSION_START, status=AppointmentStatus(start)
        )

        response = await therapist_api.post(
            f"/staff/appointments/{appointment.id}/status", json={"status": target}
        )

        assert response.status_code == 200
        [email] = emails_to(mailer, EMAIL)
        assert email.template is template
        # Only the first email of an appointment carries its link; it cannot be sent again.
        assert email.link is None

    @pytest.mark.parametrize("target", ["completed", "no_show"])
    async def test_closing_a_session_sends_nothing(
        self,
        therapist_api: httpx.AsyncClient,
        therapist: User,
        record: Client,
        make_appointment: AppointmentFactory,
        mailer: FakeMailer,
        clock: Any,
        target: str,
    ) -> None:
        appointment = await make_appointment(therapist, record, starts_at=SESSION_START)
        clock.now = appointment.ends_at

        await therapist_api.post(
            f"/staff/appointments/{appointment.id}/status", json={"status": target}
        )

        assert mailer.sent == []

    async def test_a_decline_is_not_sent_when_the_client_does_not_allow_it(
        self,
        therapist_api: httpx.AsyncClient,
        therapist: User,
        make_client_record: ClientRecordFactory,
        make_appointment: AppointmentFactory,
        mailer: FakeMailer,
    ) -> None:
        quiet = await make_client_record(therapist, email=EMAIL, email_notifications=False)
        appointment = await make_appointment(
            therapist, quiet, starts_at=SESSION_START, status=AppointmentStatus.REQUESTED
        )

        await therapist_api.post(
            f"/staff/appointments/{appointment.id}/status", json={"status": "cancelled"}
        )

        assert mailer.sent == []

    async def test_a_staff_move_sends_a_new_link_and_retires_the_old_one(
        self,
        api: httpx.AsyncClient,
        therapist_api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        await book_online(api, profile, service, mailer)
        old_token = token_of(emails_to(mailer, EMAIL)[-1])
        appointment = await db_session.scalar(select(Appointment))
        assert appointment is not None
        mailer.sent.clear()

        response = await therapist_api.post(
            f"/staff/appointments/{appointment.id}/reschedule",
            json={"starts_at": local(12).isoformat()},
        )

        assert response.status_code == 201
        [email] = emails_to(mailer, EMAIL)
        assert email.template is EmailTemplate.BOOKING_RESCHEDULED
        assert (await api.get("/public/booking", headers={"X-Booking-Token": old_token})).json()[
            "error"
        ]["code"] == "BOOKING_LINK_INVALID"
        shown = await api.get("/public/booking", headers={"X-Booking-Token": token_of(email)})
        assert shown.status_code == 200

    async def test_a_staff_move_retires_the_old_link_even_without_emails(
        self,
        api: httpx.AsyncClient,
        therapist_api: httpx.AsyncClient,
        profile: PsychologistProfile,
        service: Service,
        mailer: FakeMailer,
        db_session: AsyncSession,
    ) -> None:
        await book_online(api, profile, service, mailer)
        old_token = token_of(emails_to(mailer, EMAIL)[-1])
        appointment = await db_session.scalar(select(Appointment))
        client = await db_session.get(Client, appointment.client_id if appointment else None)
        assert appointment is not None and client is not None
        client.email_notifications = False
        await db_session.commit()
        mailer.sent.clear()

        await therapist_api.post(
            f"/staff/appointments/{appointment.id}/reschedule",
            json={"starts_at": local(12).isoformat()},
        )

        assert mailer.sent == []
        response = await api.get("/public/booking", headers={"X-Booking-Token": old_token})
        assert response.status_code == 404


def test_no_email_carries_clinical_or_contact_details_of_others() -> None:
    """Placeholders are the whole of what an email can say about a booking."""
    allowed = {
        "code",
        "minutes",
        "when",
        "new_when",
        "psychologist_name",
        "service_name",
        "client_name",
        "link",
    }
    for template in EmailTemplate:
        text = (TEMPLATE_DIR / f"{template}.txt").read_text(encoding="utf-8")
        assert placeholders(text) <= allowed, template
        if not template.startswith("staff_"):
            assert "client_name" not in placeholders(text), template
