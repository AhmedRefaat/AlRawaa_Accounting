"""
Alembic environment.

Run privately (never from the Streamlit app):

    $env:MIGRATION_DATABASE_URL = "postgresql://owner:***@ep-xxx.eu-central-1.aws.neon.tech/daftar?sslmode=require"
    alembic upgrade head

Use Neon's *direct* (non-pooled) endpoint for migrations: DDL and advisory locks need a real session.
"""

from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, pool

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import ConfigError, normalize_dsn  # noqa: E402
from app.models import metadata  # noqa: E402

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = metadata


def _url() -> str:
    raw = os.getenv("MIGRATION_DATABASE_URL") or os.getenv("DAFTAR_TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not raw:
        raise ConfigError("Set MIGRATION_DATABASE_URL (Neon direct endpoint) before running Alembic")
    return normalize_dsn(raw)


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True,
                      dialect_opts={"paramstyle": "named"}, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _url()
    args = {} if any(h in url for h in ("@localhost", "@127.0.0.1")) else {"sslmode": "require"}
    engine = create_engine(url, poolclass=pool.NullPool, connect_args=args)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
