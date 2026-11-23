"""Add the email notification preference to client records.

Revision ID: 0008
Revises: 0007
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "clients",
        sa.Column(
            "email_notifications", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    # Clients with a login account gave their address themselves; staff decide for the rest.
    op.execute("UPDATE clients SET email_notifications = true WHERE user_id IS NOT NULL")


def downgrade() -> None:
    op.drop_column("clients", "email_notifications")
