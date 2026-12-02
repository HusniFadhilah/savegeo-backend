"""Throw-away, fully migrated PostgreSQL database for the PostgreSQL-only tests."""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import sqlalchemy as sa

ADMIN_URL = os.environ.get("MIGRATION_TEST_ADMIN_URL")
BACKEND = Path(__file__).resolve().parents[1]


@contextmanager
def migrated_database(prefix: str) -> Iterator[str]:
    """Create a database, run ``alembic upgrade head`` on it, yield its URL, drop it afterwards."""
    assert ADMIN_URL, "MIGRATION_TEST_ADMIN_URL is required"
    admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    name = f"{prefix}_{uuid.uuid4().hex[:10]}"
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    url = sa.engine.make_url(ADMIN_URL).set(database=name).render_as_string(hide_password=False)
    env = {**os.environ, "DATABASE_URL": url, "APP_ENV": "development",
           "JWT_SECRET_KEY": os.environ.get("JWT_SECRET_KEY", "migration-test-key-0123456789abcdef0123456789abcdef")}
    try:
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, env=env,
                       check=True, capture_output=True, text=True)
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
