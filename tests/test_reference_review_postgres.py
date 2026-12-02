"""Review cycle of reference models through the admin API on PostgreSQL (finding C-8)."""
from __future__ import annotations

import os

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from tests.pg_support import disable_rate_limits, migrated_database

pytestmark = pytest.mark.skipif(not os.environ.get("MIGRATION_TEST_ADMIN_URL"), reason="MIGRATION_TEST_ADMIN_URL not set")


@pytest.fixture(scope="module")
def engine():
    with migrated_database("sca_c8") as url:
        db = sa.create_engine(url)
        with db.begin() as conn:
            conn.execute(sa.text("INSERT INTO admin_users (id, username, password_hash, is_superuser) VALUES (1, 'reviewer', 'x', true)"))
        yield db
        db.dispose()


@pytest.fixture()
def client(engine, monkeypatch):
    from app.core import security
    from app.db.models.admin_user import AdminUser
    from app.db.session import get_db
    from app.main import app

    disable_rate_limits(monkeypatch)
    maker = sessionmaker(bind=engine, autoflush=False)

    def override_db():
        db = maker()
        try:
            yield db
        finally:
            db.close()

    admin = AdminUser(id=1, username="reviewer", is_superuser=True, is_active=True)
    monkeypatch.setattr(security, "require_recent_mfa", lambda _admin: None)
    app.dependency_overrides[get_db] = override_db
    for dependency in (security.get_current_admin_panel, security.get_current_admin):
        app.dependency_overrides[dependency] = lambda: admin
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _entry(client, registry, key):
    body = client.get(f"/api/admin/models/registry?limit=1000&model_type={registry}").json()
    return next(item for item in body["models"] if item["key"] == key)


def test_reference_model_review_is_recorded_listed_and_audited(client, engine):
    key = "dynamic_world_v1"
    before = _entry(client, "disaster", key)
    assert before["origin"] == "reference" and before["review_status"] == "unreviewed"

    response = client.post(f"/api/admin/models/registry/disaster/{key}/review",
                           json={"decision": "approved", "reason": "Metode sudah diperiksa pemeriksa independen."})
    assert response.status_code == 200, response.text
    assert response.json()["definition_sha256"] == before["definition_sha256"]

    after = _entry(client, "disaster", key)
    assert after["review_status"] == "approved" and after["reviewer_id"] == 1 and after["reviewed_at"]
    reviews = client.get(f"/api/admin/models/registry/disaster/{key}/reviews").json()["reviews"]
    assert [item["decision"] for item in reviews] == ["approved"]
    with engine.connect() as conn:
        audit = conn.execute(sa.text("SELECT detail FROM audit_logs WHERE action = 'reference_model.review' AND resource_id = :k"),
                             {"k": f"disaster:{key}"}).scalar_one()
    assert audit["decision"] == "approved" and audit["definition_sha256"] == before["definition_sha256"]


def test_review_requires_a_reason_and_a_known_model(client):
    assert client.post("/api/admin/models/registry/carbon/does_not_exist/review",
                       json={"decision": "approved", "reason": "Alasan yang cukup panjang."}).status_code == 404
    assert client.post("/api/admin/models/registry/landcover/AlphaEarth_RF/review",
                       json={"decision": "approved", "reason": "singkat"}).status_code == 422
    assert client.post("/api/admin/models/registry/landcover/AlphaEarth_RF/review",
                       json={"decision": "maybe", "reason": "Alasan yang cukup panjang."}).status_code == 422
    assert client.post("/api/admin/models/registry/nowhere/x/review",
                       json={"decision": "approved", "reason": "Alasan yang cukup panjang."}).status_code == 422
