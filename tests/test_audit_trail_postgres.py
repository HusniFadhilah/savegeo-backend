"""Audit trail on PostgreSQL: append-only, logins and downloads recorded, no unrecorded admin change."""
from __future__ import annotations

import os
from contextlib import contextmanager

import pytest
import sqlalchemy as sa
from fastapi import Depends, FastAPI
from fastapi.responses import Response
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from tests.pg_support import disable_rate_limits, migrated_database

pytestmark = pytest.mark.skipif(not os.environ.get("MIGRATION_TEST_ADMIN_URL"), reason="MIGRATION_TEST_ADMIN_URL not set")

PASSWORD = "Audit-test-password-123"
ORIGIN = {"Origin": "http://localhost:5501"}
SQUARE = {"type": "Polygon", "coordinates": [[[107.0, -6.0], [107.01, -6.0], [107.01, -6.01], [107.0, -6.01], [107.0, -6.0]]]}


@pytest.fixture(scope="module")
def engine():
    from app.core.security import hash_password

    with migrated_database("audit_trail") as url:
        db = sa.create_engine(url)
        with db.begin() as conn:
            conn.execute(sa.text(
                "INSERT INTO admin_users (id, username, password_hash, is_superuser) VALUES (901, 'auditor', :h, true), "
                "(902, 'leaver', :h, false)"), {"h": hash_password(PASSWORD)})
            conn.execute(sa.text("INSERT INTO users (id, username, email, password_hash) VALUES (903, 'viewer1', 'v@example.test', :h)"),
                         {"h": hash_password(PASSWORD)})
        yield db
        db.dispose()


@pytest.fixture()
def override_db(engine):
    maker = sessionmaker(bind=engine, autoflush=False)

    def _override():
        db = maker()
        try:
            yield db
        finally:
            db.close()

    return _override


@pytest.fixture()
def client(override_db, monkeypatch):
    from app.core import security
    from app.db.session import get_db
    from app.main import app

    disable_rate_limits(monkeypatch)
    monkeypatch.setattr(security, "requires_admin_mfa", lambda _admin: False)
    app.dependency_overrides[get_db] = override_db
    try:
        yield TestClient(app, headers=ORIGIN, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()


def _rows(engine, where: str, **params):
    with engine.connect() as conn:
        return conn.execute(sa.text(f"SELECT * FROM audit_logs WHERE {where} ORDER BY id"), params).mappings().all()


def _scalar(engine, sql: str, **params):
    with engine.connect() as conn:
        return conn.execute(sa.text(sql), params).scalar()


@contextmanager
def _audit_table_unavailable(engine):
    with engine.begin() as conn:
        conn.execute(sa.text("ALTER TABLE audit_logs RENAME TO audit_logs_off"))
    try:
        yield
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text("ALTER TABLE audit_logs_off RENAME TO audit_logs"))


def _admin_login(client, username="auditor", password=PASSWORD):
    return client.post("/api/admin/auth/login", json={"username": username, "password": password})


# -- logins ------------------------------------------------------------------

def test_admin_login_failure_and_logout_are_recorded(client, engine):
    assert _admin_login(client, password="wrong-password").status_code == 401
    assert _admin_login(client).status_code == 200
    assert client.post("/api/admin/auth/logout").status_code == 200

    actions = [r["action"] for r in _rows(engine, "resource_type = 'admin_user' AND resource_id = '901' AND action LIKE 'auth.%'")]
    assert actions == ["auth.login_failed", "auth.login", "auth.logout"]
    assert all(r["ip_address"] for r in _rows(engine, "action LIKE 'auth.%'"))


def test_unknown_username_is_recorded_without_storing_what_was_typed(client, engine):
    assert client.post("/api/auth/login", json={"username": "typed-secret-xyz", "password": "whatever-123"}).status_code == 401

    row = _rows(engine, "action = 'auth.login_failed' AND resource_type = 'user'")[-1]
    assert row["resource_id"] is None
    assert "typed-secret-xyz" not in str(dict(row))


def test_user_login_and_logout_are_recorded(client, engine):
    assert client.post("/api/auth/login", json={"username": "viewer1", "password": PASSWORD}).status_code == 200
    assert client.post("/api/auth/logout").status_code == 200

    actions = [r["action"] for r in _rows(engine, "resource_type = 'user' AND resource_id = '903' AND action LIKE 'auth.%'")]
    assert actions == ["auth.login", "auth.logout"]


def test_login_still_works_when_the_audit_table_is_unavailable(client, engine):
    with _audit_table_unavailable(engine):
        assert _admin_login(client).status_code == 200


def test_admin_can_still_revoke_the_session_when_the_audit_table_is_unavailable(client, engine):
    assert _admin_login(client).status_code == 200

    with _audit_table_unavailable(engine):
        assert client.post("/api/admin/auth/logout").status_code == 200

    assert client.get("/api/admin/auth/me").status_code == 401


# -- admin changes ------------------------------------------------------------

def _create_company(client, name):
    return client.post("/api/admin/companies", json={"name": name, "industry_type": "forestry", "geojson": SQUARE})


def test_admin_change_is_journalled_with_actor_and_field_names_only(client, engine):
    assert _admin_login(client).status_code == 200
    response = _create_company(client, "Kawasan Tercatat")
    assert response.status_code == 201, response.text

    rows = _rows(engine, "action = 'db.insert' AND resource_type = 'company_boundaries'")
    assert rows and rows[-1]["admin_user_id"] == 901
    assert "Kawasan Tercatat" not in str(rows[-1]["detail"])


def test_admin_change_is_rolled_back_when_it_cannot_be_recorded(client, engine):
    assert _admin_login(client).status_code == 200

    with _audit_table_unavailable(engine):
        response = _create_company(client, "Kawasan Tanpa Catatan")

    assert response.status_code >= 500, response.status_code
    assert _scalar(engine, "SELECT count(*) FROM company_boundaries WHERE name = 'Kawasan Tanpa Catatan'") == 0


def test_bulk_updates_by_an_admin_are_journalled(engine):
    from app.db.models.admin_user import AdminUser
    from app.services import audit_journal

    with sessionmaker(bind=engine)() as db:
        audit_journal.bind_actor(db, 901, "127.0.0.1")
        db.query(AdminUser).filter(AdminUser.id == 901).update({AdminUser.full_name: "Bulk"}, synchronize_session=False)
        db.commit()

    assert _rows(engine, "action = 'db.bulk_update' AND resource_type = 'admin_users' AND admin_user_id = 901")


# -- downloads ----------------------------------------------------------------

@pytest.fixture()
def download_client(override_db):
    from app.core import security
    from app.core.download_audit import DownloadAuditMiddleware
    from app.db.session import get_db

    probe = FastAPI()
    probe.add_middleware(DownloadAuditMiddleware)

    @probe.get("/file")
    def file(admin=Depends(security.get_current_admin)):
        return Response(b"secret-bytes", headers={"Content-Disposition": 'attachment; filename="a.csv"'})

    @probe.get("/page")
    def page(admin=Depends(security.get_current_admin)):
        return {"ok": True}

    probe.dependency_overrides[get_db] = override_db
    return TestClient(probe)


def _bearer(engine):
    from app.core.security import create_access_token
    from app.db.models.admin_user import AdminUser

    with sessionmaker(bind=engine)() as db:
        return {"Authorization": f"Bearer {create_access_token(db.get(AdminUser, 901))}"}


def test_download_is_recorded_and_an_ordinary_response_is_not(download_client, engine, monkeypatch):
    from app.core import security

    monkeypatch.setattr(security, "requires_admin_mfa", lambda _admin: False)
    headers = _bearer(engine)
    before = len(_rows(engine, "action = 'download'"))

    assert download_client.get("/page", headers=headers).status_code == 200
    assert download_client.get("/file", headers=headers).content == b"secret-bytes"

    rows = _rows(engine, "action = 'download'")
    assert len(rows) == before + 1
    assert rows[-1]["admin_user_id"] == 901 and rows[-1]["resource_id"] == "/file"
    assert rows[-1]["detail"]["filename"] == "a.csv"


def test_no_file_leaves_when_the_download_cannot_be_recorded(download_client, engine, monkeypatch):
    from app.core import security

    monkeypatch.setattr(security, "requires_admin_mfa", lambda _admin: False)
    headers = _bearer(engine)
    with _audit_table_unavailable(engine):
        response = download_client.get("/file", headers=headers)

    assert response.status_code == 503
    assert b"secret-bytes" not in response.content


def test_main_application_records_downloads():
    from app.core.download_audit import DownloadAuditMiddleware
    from app.main import app

    assert any(m.cls is DownloadAuditMiddleware for m in app.user_middleware)


# -- append only --------------------------------------------------------------

def _insert_events(engine):
    with engine.begin() as conn:
        log_id = conn.execute(sa.text(
            "INSERT INTO audit_logs (action, resource_type, created_at) VALUES ('t.x', 't', now()) RETURNING id")).scalar()
        event_id = conn.execute(sa.text(
            "INSERT INTO dmrv_audit_events (actor_type, actor_id, action, resource_type, created_at) "
            "VALUES ('admin', 901, 't.x', 't', now()) RETURNING id")).scalar()
    return log_id, event_id


@pytest.mark.parametrize("statement", [
    "UPDATE audit_logs SET action = 'changed' WHERE id = :log",
    "DELETE FROM audit_logs WHERE id = :log",
    "TRUNCATE audit_logs",
    "UPDATE dmrv_audit_events SET action = 'changed' WHERE id = :event",
    "DELETE FROM dmrv_audit_events WHERE id = :event",
    "TRUNCATE dmrv_audit_events",
])
def test_audit_rows_cannot_be_changed_or_removed(engine, statement):
    log_id, event_id = _insert_events(engine)

    with pytest.raises(sa.exc.DBAPIError, match="append-only"):
        with engine.begin() as conn:
            conn.execute(sa.text(statement), {"log": log_id, "event": event_id})


def test_actor_cannot_be_blanked_while_the_account_exists(engine):
    with engine.begin() as conn:
        conn.execute(sa.text("INSERT INTO audit_logs (admin_user_id, action, resource_type, created_at) VALUES (901, 't.y', 't', now())"))

    with pytest.raises(sa.exc.DBAPIError, match="append-only"):
        with engine.begin() as conn:
            conn.execute(sa.text("UPDATE audit_logs SET admin_user_id = NULL WHERE action = 't.y'"))


def test_deleting_an_account_keeps_who_acted(engine):
    with engine.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO audit_logs (admin_user_id, action, resource_type, detail, created_at) "
            "VALUES (902, 't.leaver', 't', '{\"a\": 1}', now())"))
        conn.execute(sa.text("DELETE FROM admin_users WHERE id = 902"))

    row = _rows(engine, "action = 't.leaver'")[0]
    assert row["admin_user_id"] is None
    assert row["detail"] == {"a": 1, "actor_id_before_account_deletion": 902}
