"""Run Alembic migrations programmatically from app lifespan / tests."""

from __future__ import annotations

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]


def upgrade_auth_head(database_url: str | None = None) -> None:
    cfg = Config(str(ROOT / "alembic.ini"))
    if database_url:
        cfg.set_main_option("sqlalchemy.url", database_url)
    logger.info("Running alembic upgrade head…")
    command.upgrade(cfg, "head")
