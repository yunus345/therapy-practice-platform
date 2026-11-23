"""Emails about appointments, to the client and to the psychologist.

None carries clinical information, and only client emails carry the manage link. Staff
actions email a client only when the client record allows it, because an address may be
shared, for example within a family; what the client starts online always gets an answer.
"""

from dataclasses import dataclass

from app.core.config import Settings
from app.modules.catalog.service import CatalogService
from app.modules.clients.models import Client
from app.modules.clients.service import ClientService
from app.modules.notifications.formatting import format_local_time
from app.modules.notifications.service import Email, EmailQueue, EmailTemplate
from app.modules.scheduling.manage_links import ManageLinks
from app.modules.scheduling.models import Appointment, AppointmentStatus
from app.modules.users.service import UserService

PANEL_PAGE = "panel"

# Status changes by staff and the email each sends to the client.
STAFF_CHANGE_TEMPLATES = {
    (AppointmentStatus.REQUESTED, AppointmentStatus.CONFIRMED): EmailTemplate.BOOKING_APPROVED,
    (AppointmentStatus.REQUESTED, AppointmentStatus.CANCELLED): EmailTemplate.BOOKING_DECLINED,
    (
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.CANCELLED,
    ): EmailTemplate.BOOKING_CANCELLED_BY_PSYCHOLOGIST,
}


@dataclass(frozen=True)
class _Context:
    values: dict[str, str]
    timezone: str
    psychologist_email: str | None
    client: Client


class BookingEmails:
    def __init__(
        self,
        emails: EmailQueue,
        users: UserService,
        catalog: CatalogService,
        clients: ClientService,
        links: ManageLinks,
        settings: Settings,
    ) -> None:
        self._emails = emails
        self._users = users
        self._catalog = catalog
        self._clients = clients
        self._links = links
        self._settings = settings

    async def booked_online(self, appointment: Appointment, link: str, client_email: str) -> None:
        """Answer the verified address, and tell the psychologist about the new booking."""
        context = await self._context(appointment)
        requested = appointment.status is AppointmentStatus.REQUESTED
        self._send(
            client_email,
            EmailTemplate.BOOKING_RECEIVED if requested else EmailTemplate.BOOKING_CONFIRMED,
            context.values,
            link,
        )
        self._to_psychologist(
            context,
            EmailTemplate.STAFF_NEW_REQUEST if requested else EmailTemplate.STAFF_NEW_BOOKING,
        )

    async def cancelled_by_client(self, appointment: Appointment) -> None:
        context = await self._context(appointment)
        if context.client.email:
            self._send(
                context.client.email, EmailTemplate.BOOKING_CANCELLED_BY_CLIENT, context.values
            )
        self._to_psychologist(context, EmailTemplate.STAFF_BOOKING_CANCELLED)

    async def rescheduled_by_client(self, old: Appointment, new: Appointment, link: str) -> None:
        context = await self._moved_context(old, new)
        if context.client.email:
            self._send(
                context.client.email, EmailTemplate.BOOKING_RESCHEDULED, context.values, link
            )
        self._to_psychologist(context, EmailTemplate.STAFF_BOOKING_RESCHEDULED)

    async def created_by_staff(self, appointment: Appointment) -> None:
        context = await self._context(appointment)
        to = _allowed_address(context.client)
        if to:
            link = await self._links.issue(appointment)
            self._send(to, EmailTemplate.BOOKING_CONFIRMED, context.values, link)

    async def status_changed_by_staff(
        self, appointment: Appointment, from_status: AppointmentStatus
    ) -> None:
        template = STAFF_CHANGE_TEMPLATES.get((from_status, appointment.status))
        if template is None:
            return
        context = await self._context(appointment)
        to = _allowed_address(context.client)
        if to:
            self._send(to, template, context.values)

    async def rescheduled_by_staff(self, old: Appointment, new: Appointment) -> None:
        context = await self._moved_context(old, new)
        to = _allowed_address(context.client)
        if to:
            link = await self._links.issue(new)
            self._send(to, EmailTemplate.BOOKING_RESCHEDULED, context.values, link)

    async def _context(self, appointment: Appointment) -> _Context:
        profile = await self._users.get_profile(appointment.psychologist_id)
        psychologist = await self._users.get(appointment.psychologist_id)
        client = await self._clients.get(appointment.client_id)
        services = await self._catalog.get_service_summaries({appointment.service_id})
        assert profile is not None and client is not None  # noqa: S101  (foreign keys)
        names = (profile.title, profile.first_name, profile.last_name)
        return _Context(
            values={
                "psychologist_name": " ".join(name for name in names if name),
                "service_name": services[appointment.service_id].name,
                "when": format_local_time(appointment.starts_at, profile.timezone),
                "client_name": f"{client.first_name} {client.last_name}",
            },
            timezone=profile.timezone,
            psychologist_email=psychologist.email if psychologist else None,
            client=client,
        )

    async def _moved_context(self, old: Appointment, new: Appointment) -> _Context:
        context = await self._context(old)
        context.values["new_when"] = format_local_time(new.starts_at, context.timezone)
        return context

    def _to_psychologist(self, context: _Context, template: EmailTemplate) -> None:
        if context.psychologist_email:
            panel = f"{self._settings.frontend_origin}/{PANEL_PAGE}"
            self._send(context.psychologist_email, template, context.values, panel)

    def _send(
        self, to: str, template: EmailTemplate, values: dict[str, str], link: str | None = None
    ) -> None:
        self._emails.enqueue(Email(to=to, template=template, link=link, values=values))


def _allowed_address(client: Client) -> str | None:
    """Staff actions email only clients who allow it."""
    return client.email if client.email and client.email_notifications else None
