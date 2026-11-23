import uuid
from datetime import date, datetime, time
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import CHAR, ForeignKey, Index, SmallInteger, String, func, text
from sqlalchemy.dialects.postgresql import CITEXT, INET
from sqlalchemy.orm import Mapped, mapped_column

from app.core.models import (
    Base,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    pg_enum,
)

NO_OVERLAP_CONSTRAINT = "ex_appointments_no_overlap"


class AppointmentStatus(StrEnum):
    REQUESTED = "requested"
    CONFIRMED = "confirmed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    NO_SHOW = "no_show"


# The statuses that hold a slot, as in the exclusion constraint.
ACTIVE_STATUSES = frozenset({AppointmentStatus.REQUESTED, AppointmentStatus.CONFIRMED})


class BookingChannel(StrEnum):
    ONLINE = "online"
    STAFF = "staff"


class AppointmentWhen(StrEnum):
    UPCOMING = "upcoming"
    PAST = "past"
    ALL = "all"


class CancellationReason(StrEnum):
    CLIENT_REQUEST = "client_request"
    PSYCHOLOGIST_REQUEST = "psychologist_request"
    LATE_CANCELLATION = "late_cancellation"
    RESCHEDULED = "rescheduled"
    OTHER = "other"


class AvailabilityRule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Weekly working hours in the psychologist's local time. Weekday 0 is Monday."""

    __tablename__ = "availability_rules"
    __table_args__ = (
        Index("ix_availability_rules_psychologist_id_weekday", "psychologist_id", "weekday"),
    )

    psychologist_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("psychologist_profiles.user_id"))
    weekday: Mapped[int] = mapped_column(SmallInteger)
    start_time: Mapped[time]
    end_time: Mapped[time]
    valid_from: Mapped[date]
    valid_until: Mapped[date | None]


class TimeOff(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "time_off"
    __table_args__ = (
        Index("ix_time_off_psychologist_id_starts_at", "psychologist_id", "starts_at"),
    )

    psychologist_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("psychologist_profiles.user_id"))
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    # Internal only, never exposed publicly.
    reason: Mapped[str | None] = mapped_column(String(200))


class Appointment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "appointments"
    __table_args__ = (
        Index("ix_appointments_psychologist_id_starts_at", "psychologist_id", "starts_at"),
        Index("ix_appointments_client_id_starts_at", "client_id", "starts_at"),
    )

    psychologist_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("psychologist_profiles.user_id"))
    client_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("clients.id"))
    service_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("services.id"))
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    status: Mapped[AppointmentStatus] = mapped_column(
        pg_enum(AppointmentStatus, "appointment_status")
    )
    price_amount: Mapped[Decimal]
    currency: Mapped[str] = mapped_column(CHAR(3))
    booking_channel: Mapped[BookingChannel] = mapped_column(
        pg_enum(BookingChannel, "booking_channel")
    )
    # Null when a client booked online without an account; staff bookings name the user.
    booked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    rescheduled_from_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("appointments.id"), unique=True
    )
    cancelled_at: Mapped[datetime | None]
    cancelled_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    cancellation_reason: Mapped[CancellationReason | None] = mapped_column(
        pg_enum(CancellationReason, "cancellation_reason")
    )


class AppointmentStatusHistory(UUIDPrimaryKeyMixin, Base):
    """Append-only: the application role holds no UPDATE or DELETE privilege here."""

    __tablename__ = "appointment_status_history"
    __table_args__ = (
        Index(
            "ix_appointment_status_history_appointment_id_changed_at",
            "appointment_id",
            "changed_at",
        ),
    )

    appointment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("appointments.id"))
    from_status: Mapped[AppointmentStatus | None] = mapped_column(
        pg_enum(AppointmentStatus, "appointment_status")
    )
    to_status: Mapped[AppointmentStatus] = mapped_column(
        pg_enum(AppointmentStatus, "appointment_status")
    )
    changed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    changed_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # A category instead of free text, which could end up holding health information.
    reason_category: Mapped[CancellationReason | None] = mapped_column(
        pg_enum(CancellationReason, "cancellation_reason")
    )


class BookingRequestStatus(StrEnum):
    PENDING = "pending"
    BOOKED = "booked"
    # The code was right, but the time was taken or closed in the meantime.
    SLOT_LOST = "slot_lost"
    # Too many wrong codes.
    LOCKED = "locked"
    # The code was never entered in time.
    EXPIRED = "expired"


class BookingRequest(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A visitor's request to book, waiting for the code sent to their email.

    It keeps the contact details as submitted, which may differ from a matched client's
    record. Requests that never get booked lose their personal fields a day after they
    expire, and the anonymous rest stays for analysing the booking flow.
    """

    __tablename__ = "booking_requests"
    __table_args__ = (
        Index("ix_booking_requests_email_created_at", "email", "created_at"),
        Index(
            "ix_booking_requests_expires_at_not_anonymized",
            "expires_at",
            postgresql_where=text("anonymized_at IS NULL"),
        ),
    )

    psychologist_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("psychologist_profiles.user_id"))
    service_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("services.id"))
    starts_at: Mapped[datetime]
    first_name: Mapped[str | None]
    last_name: Mapped[str | None]
    email: Mapped[str | None] = mapped_column(CITEXT)
    phone: Mapped[str | None]
    kvkk_disclosure_version: Mapped[str] = mapped_column(String(32))
    code_hash: Mapped[str] = mapped_column(String(64))
    failed_attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    expires_at: Mapped[datetime]
    status: Mapped[BookingRequestStatus] = mapped_column(
        pg_enum(BookingRequestStatus, "booking_request_status"), server_default=text("'pending'")
    )
    verified_at: Mapped[datetime | None]
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("appointments.id"), unique=True
    )
    client_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("clients.id"))
    # Set when several of the psychologist's clients share the email; the newest was used.
    needs_review: Mapped[bool] = mapped_column(server_default=text("false"))
    # Set when the submitted name or phone differs from the matched client's record.
    details_differ: Mapped[bool] = mapped_column(server_default=text("false"))
    ip_address: Mapped[str | None] = mapped_column(INET)
    anonymized_at: Mapped[datetime | None]


class BookingToken(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Access to one appointment for the client, through the link in their emails.

    Only the hash is stored. A token expires when its appointment ends; a reschedule
    revokes it, and the new appointment gets a token of its own.
    """

    __tablename__ = "booking_tokens"

    appointment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("appointments.id"), unique=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
