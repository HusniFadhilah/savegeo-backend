"""Query-count and volume audit of the list endpoints that grow with data (finding C-7).

Runs on a real PostgreSQL with the full migrated schema. Each endpoint is seeded with
thousands of rows and requested through the real application. The audit asserts that

* the number of SQL statements does not depend on the page size or the table size
  (no per-row queries for the plain lists; a fixed budget per event for the wildfire page);
* a deep page returns promptly and does not read the whole table;
* ``X-Total-Count`` equals the seeded total and ``limit`` is honoured.

Skipped unless MIGRATION_TEST_ADMIN_URL points at a server where the test may create
and drop a throw-away database (same convention as test_schema_reconciliation_postgres).
Tune the volume with ``VOLUME_TEST_ROWS`` (default 5000; the C-7 report run used 20000).
"""
from __future__ import annotations

import os
import time

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from tests.pg_support import disable_rate_limits, migrated_database

ADMIN_URL = os.environ.get("MIGRATION_TEST_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="MIGRATION_TEST_ADMIN_URL not set")

ROWS = int(os.environ.get("VOLUME_TEST_ROWS", "5000"))
DEEP_PAGE_SECONDS = 3.0

SEEDS = {
    "admin_users": (
        "INSERT INTO admin_users (username, password_hash, is_superuser, created_at) "
        "SELECT 'vol_user_' || g, 'x', false, now() - (g || ' seconds')::interval FROM generate_series(1, :n) g"
    ),
    "gee_credentials": (
        "INSERT INTO gee_credentials (label, project_id, client_email, json_filename, bucket_path) "
        "SELECT 'cred' || g, 'proj', 'svc' || g || '@example.test', 'f' || g || '.json', 'gs://b/' || g "
        "FROM generate_series(1, :n) g"
    ),
    "uploaded_models": (
        "INSERT INTO uploaded_models (name, display_name, model_type, filename, filepath, is_active, lifecycle_state, uploaded_by, approved_by, approval_digest) "
        "SELECT 'vol_model_' || g, 'Model ' || g, 'onnx', 'm' || g || '.onnx', '/models/m' || g || '.onnx', true, 'active', 1, 2, 'digest' "
        "FROM generate_series(1, :n) g"
    ),
    "roles": "INSERT INTO roles (name, is_viewer) SELECT 'vol_role_' || g, false FROM generate_series(1, :n) g",
    "organizations": (
        "INSERT INTO organizations (id, name, created_by) "
        "SELECT 'org-' || g, 'Organisasi ' || g, 'admin:1' FROM generate_series(1, :n) g"
    ),
    "organization_members": (
        "INSERT INTO organization_members (id, organization_id, principal_type, principal_id, role) "
        "SELECT 'om-' || g, 'org-' || g, 'admin', 1, 'owner' FROM generate_series(1, :n) g"
    ),
    "dmrv_projects": (
        "INSERT INTO dmrv_projects (id, name, activity_type, status, revision, organization_id) "
        "SELECT 'prj-' || g, 'Proyek ' || g, 'arr', 'draft', 1, 'org-' || g FROM generate_series(1, :n) g"
    ),
    "dmrv_project_members": (
        "INSERT INTO dmrv_project_members (project_id, principal_type, principal_id, role, added_by) "
        "SELECT 'prj-' || g, 'admin', 1, 'owner', 'admin:1' FROM generate_series(1, :n) g"
    ),
    "disaster_events": (
        "INSERT INTO disaster_events (name, disaster_type, status, is_public, year, event_date) "
        "SELECT 'Event ' || g, 'flood', 'published', true, 2020 + (g % 6), "
        "date '2020-01-01' + (g % 2000) FROM generate_series(1, :n) g"
    ),
}

# path, response key holding the rows, seeded table, extra query string
ENDPOINTS = [
    ("/api/admin/users", "users", "admin_users", ""),
    ("/api/admin/gee/credentials", "credentials", "gee_credentials", ""),
    ("/api/admin/models", "models", "uploaded_models", ""),
    ("/api/admin/roles", "roles", "roles", ""),
    ("/api/disasters", None, "disaster_events", ""),
    ("/api/organizations", None, "organizations", ""),
    ("/api/dmrv/projects", None, "dmrv_projects", ""),
]


@pytest.fixture(scope="module")
def volume_db():
    with migrated_database("sca_c7") as url:
        engine = sa.create_engine(url)
        with engine.begin() as conn:
            for table, statement in SEEDS.items():
                conn.execute(sa.text(statement), {"n": ROWS})
                conn.execute(sa.text(f"ANALYZE {table}"))
        try:
            yield engine
        finally:
            engine.dispose()


class _Statements:
    def __init__(self, engine):
        self.engine, self.count = engine, 0

    def _hit(self, *_args):
        self.count += 1

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._hit)
        return self

    def __exit__(self, *_exc):
        event.remove(self.engine, "before_cursor_execute", self._hit)


@pytest.fixture()
def client(volume_db, monkeypatch):
    disable_rate_limits(monkeypatch)
    from app.core import security
    from app.db.models.admin_user import AdminUser
    from app.db.session import get_db
    from app.main import app

    maker = sessionmaker(bind=volume_db, autoflush=False)

    def override_db():
        db = maker()
        try:
            yield db
        finally:
            db.close()

    admin_user = AdminUser(id=1, username="volume-audit", is_superuser=True, is_active=True)
    app.dependency_overrides[get_db] = override_db
    for dependency in (security.get_current_admin_panel, security.get_current_admin, security.get_current_app_viewer,
                       security.get_current_disaster_viewer):
        app.dependency_overrides[dependency] = lambda: admin_user
    try:
        yield TestClient(app, raise_server_exceptions=True)
    finally:
        app.dependency_overrides.clear()


def _rows(body, key):
    return body if key is None and isinstance(body, list) else (body[key] if key else body.get("events", body))


@pytest.mark.parametrize("path,key,table,query", ENDPOINTS)
def test_list_endpoint_statement_count_is_independent_of_page_and_table_size(volume_db, client, path, key, table, query):
    counts = {}
    for limit in (10, 200):
        with _Statements(volume_db) as statements:
            response = client.get(f"{path}?limit={limit}&offset=0{query}")
        assert response.status_code == 200, response.text
        counts[limit] = statements.count
        assert int(response.headers["X-Total-Count"]) >= ROWS
        body = response.json()
        rows = body if isinstance(body, list) else body.get(key) if key else body
        if key is None and isinstance(body, dict):
            rows = next(value for value in body.values() if isinstance(value, list))
        assert len(rows) == min(limit, int(response.headers["X-Total-Count"]))
    print(f"C7-AUDIT {path} rows={ROWS} statements(limit10)={counts[10]} statements(limit200)={counts[200]}")
    assert counts[10] == counts[200], f"{path}: {counts} statements, the count grows with the page size"
    assert counts[10] <= 12, f"{path}: {counts[10]} statements for one list request"


@pytest.mark.parametrize("path,key,table,query", ENDPOINTS)
def test_deep_page_is_prompt_and_sized_by_limit(volume_db, client, path, key, table, query):
    started = time.perf_counter()
    response = client.get(f"{path}?limit=25&offset={ROWS - 30}{query}")
    elapsed = time.perf_counter() - started
    assert response.status_code == 200, response.text
    print(f"C7-AUDIT {path} rows={ROWS} deep_page_seconds={elapsed:.3f}")
    assert elapsed < DEEP_PAGE_SECONDS, f"{path}: deep page took {elapsed:.2f}s with {ROWS} rows"
    assert int(response.headers["X-Total-Count"]) >= ROWS
    body = response.json()
    rows = body if isinstance(body, list) else next(value for value in body.values() if isinstance(value, list))
    assert 0 < len(rows) <= 25


def test_wildfire_event_page_uses_a_bounded_number_of_statements_per_event(volume_db, client):
    with volume_db.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO disaster_events (name, disaster_type, status, is_public, year, slug, hotspot_last_synced_at) "
            "SELECT 'Karhutla ' || g, 'forest_fire', 'published', true, 2024, 'karhutla-' || g, now() "
            "FROM generate_series(1, :n) g"), {"n": ROWS})
        conn.execute(sa.text("ANALYZE disaster_events"))
    counts = {}
    for limit in (5, 50):
        with _Statements(volume_db) as statements:
            response = client.get(f"/api/disasters/wildfires/events?limit={limit}")
        assert response.status_code == 200, response.text
        assert int(response.headers["X-Total-Count"]) >= ROWS
        assert len(response.json()["events"]) == limit
        counts[limit] = statements.count
    per_event = (counts[50] - counts[5]) / 45
    print(f"C7-AUDIT /api/disasters/wildfires/events rows={ROWS} statements(limit5)={counts[5]} statements(limit50)={counts[50]} per_event={per_event:.2f}")
    # Hotspot counts and burned-area analyses are both read once per page.
    assert per_event == 0, f"{per_event:.2f} statements per event ({counts})"
    started = time.perf_counter()
    assert client.get(f"/api/disasters/wildfires/events?limit=20&offset={ROWS - 25}").status_code == 200
    assert time.perf_counter() - started < DEEP_PAGE_SECONDS


def test_burned_area_is_read_once_per_page_and_matches_the_per_event_path(volume_db, client, monkeypatch):
    """Published burned-area results for a whole page cost a fixed number of queries and give the same values."""
    from app.api.routes import wildfire_events
    from app.services import disaster_capability_service

    with volume_db.begin() as conn:
        conn.execute(sa.text(
            "INSERT INTO disaster_events (name, disaster_type, status, is_public, year, slug, hotspot_last_synced_at) "
            "SELECT 'Analisis ' || g, 'forest_fire', 'published', true, 2023, 'analisis-' || g, now() "
            "FROM generate_series(1, 60) g"))
        conn.execute(sa.text(
            "INSERT INTO disaster_aois (event_id, geojson) SELECT id, '{}'::jsonb FROM disaster_events WHERE slug LIKE 'analisis-%'"))
        conn.execute(sa.text(
            "INSERT INTO analysis_runs (event_id, model_id, aoi_id, status, completed_at) "
            "SELECT a.event_id, 'fire_burned_area_v1', a.id, 'completed', now() FROM disaster_aois a "
            "JOIN disaster_events e ON e.id = a.event_id WHERE e.slug LIKE 'analisis-%'"))
        conn.execute(sa.text(
            "INSERT INTO analysis_results (run_id, is_published, statistics, provenance, tile_url, published_at) "
            "SELECT r.id, true, jsonb_build_object('area_ha', 100 + r.event_id % 7, 'product', 'test'), '{}'::jsonb, 'x', now() "
            "FROM analysis_runs r JOIN disaster_events e ON e.id = r.event_id WHERE e.slug LIKE 'analisis-%'"))
    monkeypatch.setattr(disaster_capability_service, "validate_persisted_result",
                        lambda *_a, **_k: disaster_capability_service.CapabilityCheck(True, "ok", ()))
    from app.db.models.disaster_event import DisasterEvent

    maker = sessionmaker(bind=volume_db, autoflush=False)
    with maker() as db:
        events = db.execute(sa.select(DisasterEvent).where(DisasterEvent.slug.like("analisis-%"))).scalars().all()
        assert len(events) == 60
        single = {event.id: wildfire_events._published_burned_area(db, event) for event in events}
    with maker() as db:
        events = db.execute(sa.select(DisasterEvent).where(DisasterEvent.slug.like("analisis-%"))).scalars().all()
        with _Statements(volume_db) as statements:
            preloaded = wildfire_events.disaster_repo.list_published_analyses_batch(
                db, [event.id for event in events], "fire_burned_area_v1")
            batched = {event.id: wildfire_events._published_burned_area(db, event, preloaded) for event in events}
    assert batched == single and all(value and value["area_ha"] >= 100 for value in batched.values())
    assert statements.count <= 3, f"{statements.count} statements for 60 events"
