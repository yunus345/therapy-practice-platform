"""Add booking requests, for booking without an account.

Online bookings no longer have a user behind them, so the booking user of an
appointment and the creator of a client may be null. Staff bookings still name the
user who made them.

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from app.core.migrations import add_updated_at_trigger, id_column, timestamp_columns

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERSONAL_FIELDS = ("first_name", "last_name", "email", "phone")


def upgrade() -> None:
    op.alter_column("appointments", "booked_by_user_id", nullable=True)
    op.create_check_constraint(
        "staff_booking_has_booker",
        "appointments",
        "booking_channel = 'online' OR booked_by_user_id IS NOT NULL",
    )
    op.alter_column("clients", "created_by_user_id", nullable=True)

    op.execute(
        "CREATE TYPE booking_request_status AS ENUM "
        "('pending', 'booked', 'slot_lost', 'locked', 'expired')"
    )
    op.create_table(
        "booking_requests",
        id_column(),
        sa.Column(
            "psychologist_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("psychologist_profiles.user_id"),
            nullable=False,
        ),
        sa.Column(
            "service_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("services.id"),
            nullable=False,
        ),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_name", sa.Text()),
        sa.Column("last_name", sa.Text()),
        sa.Column("email", postgresql.CITEXT()),
        sa.Column("phone", sa.Text()),
        sa.Column("kvkk_disclosure_version", sa.String(32), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column(
            "failed_attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(name="booking_request_status", create_type=False),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column(
            "appointment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("appointments.id"),
            unique=True,
        ),
        sa.Column("client_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("clients.id")),
        sa.Column("needs_review", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "details_differ", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("ip_address", postgresql.INET()),
        sa.Column("anonymized_at", sa.DateTime(timezone=True)),
        *timestamp_columns(),
        sa.CheckConstraint("failed_attempts >= 0", name="failed_attempts_not_negative"),
        # Personal fields are either all present or, once anonymized, all gone.
        sa.CheckConstraint(
            "anonymized_at IS NOT NULL OR ("
            + " AND ".join(f"{name} IS NOT NULL" for name in PERSONAL_FIELDS)
            + ")",
            name="personal_fields_until_anonymized",
        ),
        sa.CheckConstraint(
            "anonymized_at IS NULL OR ("
            + " AND ".join(f"{name} IS NULL" for name in (*PERSONAL_FIELDS, "ip_address"))
            + ")",
            name="no_personal_fields_after_anonymized",
        ),
        sa.CheckConstraint(
            "status <> 'booked' OR (appointment_id IS NOT NULL AND client_id IS NOT NULL "
            "AND verified_at IS NOT NULL AND anonymized_at IS NULL)",
            name="booked_has_appointment",
        ),
    )
    op.create_index(
        "ix_booking_requests_email_created_at", "booking_requests", ["email", "created_at"]
    )
    op.create_index(
        "ix_booking_requests_expires_at_not_anonymized",
        "booking_requests",
        ["expires_at"],
        postgresql_where=sa.text("anonymized_at IS NULL"),
    )
    add_updated_at_trigger("booking_requests")


def downgrade() -> None:
    op.drop_table("booking_requests")
    op.execute("DROP TYPE booking_request_status")
    # Fails while online bookings or clients without a user exist: there is no user to
    # put back, and deleting the rows would lose real appointments.
    op.alter_column("clients", "created_by_user_id", nullable=False)
    op.drop_constraint("ck_appointments_staff_booking_has_booker", "appointments")
    op.alter_column("appointments", "booked_by_user_id", nullable=False)
