"""Active sweep of every route against the migrated schema (finding C-12).

Two passes over the real application on a throw-away PostgreSQL:

1. **Unauthenticated, every method.** No route may answer 5xx. Protected routes must
   refuse (401/403/405/422/429...), public ones must validate their input.
2. **Authenticated GET with every outbound call failing.** Each GET route is requested
   as a superuser while all provider traffic (urllib3 and httpx) raises a connection
   error, which is the "provider outage" scenario. A route may answer 2xx or a clean
   4xx/502/503/504 problem document; an unhandled exception (500) is a defect.

Routes whose behaviour is an intentional, documented 5xx are listed in ``ACCEPTED_5XX``
with the reason. Skipped unless MIGRATION_TEST_ADMIN_URL is set (same convention as the
other PostgreSQL tests).
"""
from __future__ import annotations

import os
import re
import uuid

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from tests.pg_support import disable_rate_limits, migrated_database

ADMIN_URL = os.environ.get("MIGRATION_TEST_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="MIGRATION_TEST_ADMIN_URL not set")

CLEAN_SERVER_ERRORS = {502, 503, 504}
# (method, path template) -> reason a plain 500 is accepted. Keep this empty if possible.
ACCEPTED_5XX: dict[tuple[str, str], str] = {}
SKIPPED_PATHS = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}
# Routes that stream forever or start long local work; a sweep must not wait on them.
NOT_SWEPT_GET = re.compile(r"(/stream$|/events/stream|/download$|/export$)")


@pytest.fixture(scope="module")
def database_url():
    with migrated_database("sca_c12") as url:
        yield url


def _sample(schema: dict) -> str:
    if schema.get("type") == "integer":
        return "1"
    if schema.get("format") == "uuid":
        return str(uuid.uuid4())
    return "sample"


def _operations():
    """(method, path template, concrete path) for every operation in the OpenAPI schema."""
    from app.main import app

    for template, operations in app.openapi()["paths"].items():
        if template in SKIPPED_PATHS:
            continue
        for method, operation in operations.items():
            if method.upper() not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
                continue
            path = template
            for parameter in operation.get("parameters", []):
                if parameter.get("in") == "path":
                    path = path.replace("{" + parameter["name"] + "}", _sample(parameter.get("schema", {})))
            yield method.upper(), template, path


@pytest.fixture()
def app_client(database_url, monkeypatch):
    from app.db import session as session_module
    from app.main import app

    disable_rate_limits(monkeypatch)
    engine = sa.create_engine(database_url)
    maker = sessionmaker(bind=engine, autoflush=False)

    def override_db():
        db = maker()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[session_module.get_db] = override_db
    monkeypatch.setattr(session_module, "SessionLocal", maker)
    try:
        yield app, TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _fail_outbound(monkeypatch):
    """Make every provider call fail the way a real outage does (refused connection)."""
    import httpx
    import urllib3
    import urllib3.connectionpool as pool

    def refuse_urllib3(*_args, **_kwargs):
        raise urllib3.exceptions.ProtocolError("outbound traffic disabled by the endpoint sweep")

    def refuse_httpx(*_args, **_kwargs):
        raise httpx.ConnectError("outbound traffic disabled by the endpoint sweep")

    async def refuse_httpx_async(*_args, **_kwargs):
        raise httpx.ConnectError("outbound traffic disabled by the endpoint sweep")

    monkeypatch.setattr(pool.HTTPConnectionPool, "urlopen", refuse_urllib3)
    monkeypatch.setattr(httpx.Client, "send", refuse_httpx)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse_httpx_async)


def test_every_operation_is_covered_by_the_sweep():
    operations = list(_operations())
    assert len(operations) > 250
    assert {method for method, _t, _p in operations} >= {"GET", "POST", "PUT", "DELETE"}


def test_unauthenticated_requests_never_cause_a_server_error(app_client, monkeypatch):
    _fail_outbound(monkeypatch)
    _app, client = app_client
    failures = []
    for method, template, path in _operations():
        if NOT_SWEPT_GET.search(template):
            continue
        response = client.request(method, path, json={} if method in {"POST", "PUT", "PATCH"} else None)
        server_error = response.status_code >= 500 and response.status_code not in CLEAN_SERVER_ERRORS
        if server_error and (method, template) not in ACCEPTED_5XX:
            failures.append(f"{method} {template} -> {response.status_code}")
    print(f"C12-SWEEP unauthenticated operations={len(list(_operations()))} server_errors={len(failures)}")
    assert not failures, "unauthenticated 5xx: " + ", ".join(failures)


def test_authenticated_get_routes_survive_a_total_provider_outage(app_client, monkeypatch):
    from app.core import security
    from app.db.models.admin_user import AdminUser

    app, client = app_client
    _fail_outbound(monkeypatch)
    admin_user = AdminUser(id=1, username="sweep", is_superuser=True, is_active=True)
    for dependency in (security.get_current_admin_panel, security.get_current_admin, security.get_current_app_viewer,
                       security.get_current_disaster_viewer):
        app.dependency_overrides[dependency] = lambda: admin_user
    failures, swept = [], 0
    for method, template, path in _operations():
        if method != "GET" or NOT_SWEPT_GET.search(template):
            continue
        response = client.get(path)
        swept += 1
        server_error = response.status_code >= 500 and response.status_code not in CLEAN_SERVER_ERRORS
        if server_error and ("GET", template) not in ACCEPTED_5XX:
            failures.append(f"GET {template} -> {response.status_code}")
        elif response.status_code in CLEAN_SERVER_ERRORS:
            assert "json" in response.headers.get("content-type", ""), f"GET {template}: non-JSON {response.status_code}"
    print(f"C12-SWEEP authenticated get_routes={swept} server_errors={len(failures)}")
    assert swept > 100
    assert not failures, "authenticated GET 5xx: " + ", ".join(failures)
