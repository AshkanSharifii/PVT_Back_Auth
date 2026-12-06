"""Initial auth schema (tenants through signup_requests).

Revision ID: 0001_auth_schema
Revises:
Create Date: 2026-11-27
"""

from __future__ import annotations

from alembic import op

from app.db.base import Base
import app.db.models  # noqa: F401

revision = "0001_auth_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
