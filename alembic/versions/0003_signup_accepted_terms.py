"""Add accepted_terms to signup_requests.

Revision ID: 0003_signup_accepted_terms
Revises: 0002_signup_medical_council
Create Date: 2026-12-05
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_signup_accepted_terms"
down_revision = "0002_signup_medical_council"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "signup_requests",
        sa.Column("accepted_terms", sa.Boolean(), nullable=True),
    )
    op.execute("UPDATE signup_requests SET accepted_terms = true WHERE accepted_terms IS NULL")
    op.alter_column("signup_requests", "accepted_terms", nullable=False)


def downgrade() -> None:
    op.drop_column("signup_requests", "accepted_terms")
