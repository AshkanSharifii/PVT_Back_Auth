"""Add medical council number to users and signups.

Revision ID: 0002_signup_medical_council
Revises: 0001_auth_schema
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_signup_medical_council"
down_revision = "0001_auth_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("medical_council_number", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_users_medical_council_number",
        "users",
        ["medical_council_number"],
        unique=False,
    )

    op.add_column(
        "signup_requests",
        sa.Column("medical_council_number", sa.String(length=64), nullable=True),
    )
    op.execute(
        "UPDATE signup_requests SET medical_council_number = 'legacy' WHERE medical_council_number IS NULL"
    )
    op.alter_column("signup_requests", "medical_council_number", nullable=False)
    op.create_index(
        "ix_signup_requests_medical_council_number",
        "signup_requests",
        ["medical_council_number"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_signup_requests_medical_council_number", table_name="signup_requests")
    op.drop_column("signup_requests", "medical_council_number")
    op.drop_index("ix_users_medical_council_number", table_name="users")
    op.drop_column("users", "medical_council_number")
