"""Add the booking mode and WhatsApp settings to psychologist profiles.

Revision ID: 0007
Revises: 0006
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE TYPE booking_mode AS ENUM ('online', 'whatsapp', 'both')")
    op.add_column(
        "psychologist_profiles",
        sa.Column(
            "booking_mode",
            postgresql.ENUM(name="booking_mode", create_type=False),
            server_default=sa.text("'online'"),
            nullable=False,
        ),
    )
    op.add_column("psychologist_profiles", sa.Column("whatsapp_number", sa.String(16)))
    op.add_column("psychologist_profiles", sa.Column("whatsapp_message", sa.String(500)))
    op.create_check_constraint(
        "whatsapp_number_e164",
        "psychologist_profiles",
        r"whatsapp_number ~ '^\+[1-9][0-9]{7,14}$'",
    )
    op.create_check_constraint(
        "whatsapp_number_required",
        "psychologist_profiles",
        "booking_mode = 'online' OR whatsapp_number IS NOT NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_psychologist_profiles_whatsapp_number_required", "psychologist_profiles"
    )
    op.drop_constraint("ck_psychologist_profiles_whatsapp_number_e164", "psychologist_profiles")
    op.drop_column("psychologist_profiles", "whatsapp_message")
    op.drop_column("psychologist_profiles", "whatsapp_number")
    op.drop_column("psychologist_profiles", "booking_mode")
    op.execute("DROP TYPE booking_mode")
