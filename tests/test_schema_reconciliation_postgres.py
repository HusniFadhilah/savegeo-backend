"""PostgreSQL tests for migration 0070 and the model/schema drift ratchet (finding C-6).

Skipped unless MIGRATION_TEST_ADMIN_URL points at a PostgreSQL server where the
test may create and drop throw-away databases, for example
``postgresql+psycopg://postgres@127.0.0.1:5432/postgres``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

ADMIN_URL = os.environ.get("MIGRATION_TEST_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="MIGRATION_TEST_ADMIN_URL not set")

BACKEND = Path(__file__).resolve().parents[1]
PRIOR = "0069_blue_carbon_open_catalog_db"
# Marker tables created by a migration to remember which rows it owns. They are
# intentionally absent from the models.
INTENTIONAL_EXTRA_TABLES = {"_viewer_feature_permission_ownership", "_viewer_feature_role_permission_ownership"}


def _alembic(database_url: str, *args: str) -> None:
    env = {**os.environ, "DATABASE_URL": database_url, "APP_ENV": "development"}
    env.setdefault("JWT_SECRET_KEY", "migration-test-key-0123456789abcdef0123456789abcdef")
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture()
def database_url():
    admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    name = f"sca_c6_{uuid.uuid4().hex[:10]}"
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
    url = sa.engine.make_url(ADMIN_URL).set(database=name).render_as_string(hide_password=False)
    try:
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _drift(url: str) -> list[str]:
    from app.db.base import Base
    import app.db.models  # noqa: F401

    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn, opts={"compare_type": True})
            diffs = compare_metadata(ctx, Base.metadata)
    finally:
        engine.dispose()
    flat = []
    for item in diffs:
        flat.extend(item if isinstance(item, list) else [item])
    return [
        str(d)[:160]
        for d in flat
        if not (d[0] == "remove_table" and d[1].name in INTENTIONAL_EXTRA_TABLES)
    ]


def test_models_match_migrated_schema(database_url):
    _alembic(database_url, "upgrade", "head")
    assert _drift(database_url) == []


def test_upgrade_preserves_rows_and_fills_missing_timestamps(database_url):
    _alembic(database_url, "upgrade", PRIOR)
    engine = sa.create_engine(database_url)
    manifest = {"plots": [{"id": "P1", "area_m2": 400}], "nested": {"a": [1, 2, 3]}}
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO carbon_calibration_datasets "
                "(dataset_id, name, manifest, created_at, updated_at) "
                "VALUES ('d1', 'Dataset uji', CAST(:m AS json), now(), now())"
            ),
            {"m": json.dumps(manifest)},
        )
        conn.execute(
            sa.text(
                "INSERT INTO dmrv_idempotency_keys "
                "(principal_key, key, request_hash, response_status, response_body, created_at) "
                "VALUES ('p', 'k1', 'h', 200, '{}'::jsonb, NULL), ('p', 'k2', 'h', 200, '{}'::jsonb, now())"
            )
        )
    _alembic(database_url, "upgrade", "head")
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT count(*) FROM carbon_calibration_datasets")).scalar() == 1
        stored = conn.execute(sa.text("SELECT manifest FROM carbon_calibration_datasets")).scalar()
        assert stored == manifest
        col = conn.execute(
            sa.text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = 'carbon_calibration_datasets' AND column_name = 'manifest'"
            )
        ).scalar()
        assert col == "jsonb"
        rows = dict(conn.execute(sa.text("SELECT key, created_at IS NULL FROM dmrv_idempotency_keys")).all())
        assert rows == {"k1": False, "k2": False}
        epoch_rows = conn.execute(
            sa.text("SELECT count(*) FROM dmrv_idempotency_keys WHERE key = 'k1' AND created_at = TIMESTAMPTZ 'epoch'")
        ).scalar()
        assert epoch_rows == 1, "a missing timestamp must be filled with the visible epoch sentinel"
        nullable = conn.execute(
            sa.text(
                "SELECT is_nullable FROM information_schema.columns "
                "WHERE table_name = 'dmrv_idempotency_keys' AND column_name = 'created_at'"
            )
        ).scalar()
        assert nullable == "NO"
        with pytest.raises(sa.exc.IntegrityError):
            with conn.begin_nested():
                conn.execute(sa.text("UPDATE dmrv_idempotency_keys SET created_at = NULL WHERE key = 'k2'"))
    engine.dispose()


def test_down_and_up_again_is_repeatable(database_url):
    _alembic(database_url, "upgrade", "head")
    _alembic(database_url, "downgrade", PRIOR)
    _alembic(database_url, "upgrade", "head")
    assert _drift(database_url) == []
