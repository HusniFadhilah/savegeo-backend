"""Error contract tests (finding C-3): one registry, documented in OpenAPI, no leakage."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from fastapi import APIRouter, HTTPException
from fastapi.testclient import TestClient

from app.core.problem import (
    DOMAIN_ERROR_CODES,
    PROBLEM_RESPONSES,
    STATUS_CODE_NAMES,
    is_registered_code,
    status_code_name,
)
from app.main import app

APP_DIR = Path(__file__).resolve().parents[1] / "app"


def _literal_codes() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in APP_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if (
                        isinstance(key, ast.Constant) and key.value == "code"
                        and isinstance(value, ast.Constant) and isinstance(value.value, str)
                    ):
                        found.setdefault(value.value, set()).add(path.name)
            elif (
                isinstance(node, ast.keyword) and node.arg == "code"
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
            ):
                found.setdefault(node.value.value, set()).add(path.name)
    return found


def test_every_literal_error_code_in_the_app_is_registered():
    # ``code`` is also a plain data field in a few non-error payloads (region codes).
    data_fields = {"code", "unknown"}
    unregistered = {
        code: sorted(files)
        for code, files in _literal_codes().items()
        if code not in data_fields and not is_registered_code(code)
    }
    assert unregistered == {}, f"register new error codes in app/core/problem.py: {unregistered}"


def test_registered_codes_are_lowercase_snake_case():
    for code in DOMAIN_ERROR_CODES:
        assert code == code.lower() and code.replace("_", "").isalnum(), code


def test_status_names_are_unique_and_total():
    assert len(set(STATUS_CODE_NAMES.values())) == len(STATUS_CODE_NAMES)
    assert status_code_name(418) == "http_418"


def test_openapi_documents_the_problem_schema_on_every_operation():
    spec = app.openapi()
    assert "ProblemDetails" in spec["components"]["schemas"]
    required = {str(status) for status in PROBLEM_RESPONSES}
    missing = []
    for path, operations in spec["paths"].items():
        for method, operation in operations.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            declared = set(operation.get("responses", {}))
            if not required <= declared:
                missing.append(f"{method.upper()} {path}")
    assert missing == []


@pytest.fixture(scope="module")
def client():
    """Mount throw-away failing routes once, and remove them so other tests never see them."""
    router = APIRouter(prefix="/__contract")

    @router.get("/domain")
    def domain():
        raise HTTPException(422, {"code": "invalid_year", "message": "Tahun tidak valid."})

    @router.get("/spoofed")
    def spoofed():
        raise HTTPException(400, {"code": "totally_made_up_code", "message": "x"})

    @router.get("/not-implemented")
    def not_implemented():
        raise HTTPException(501, "WORKFLOW_EXECUTION_UNAVAILABLE")

    @router.get("/unavailable")
    def unavailable():
        raise HTTPException(503, "upstream said: postgresql://user:hunter2@db.internal")

    @router.get("/boom")
    def boom():
        raise RuntimeError("postgresql://user:hunter2@db.internal/app failed at /srv/app/secret.py")

    before = len(app.router.routes)
    app.include_router(router)
    app.openapi_schema = None
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        del app.router.routes[before:]
        app.openapi_schema = None


def test_domain_code_is_preserved_and_unregistered_code_falls_back(client):
    ok = client.get("/__contract/domain")
    assert ok.status_code == 422
    assert ok.headers["content-type"].startswith("application/problem+json")
    assert ok.json()["code"] == "invalid_year"
    spoof = client.get("/__contract/spoofed")
    assert spoof.json()["code"] == "bad_request"


def test_internal_error_body_never_contains_exception_text(client):
    response = client.get("/__contract/boom")
    assert response.status_code == 500
    body = response.text
    assert "hunter2" not in body and "secret.py" not in body and "postgresql://" not in body
    payload = response.json()
    assert payload["code"] == "internal_error"
    assert payload["request_id"]


def test_not_implemented_is_not_reported_as_an_internal_error(client):
    """OBS-21: a 501 must say the feature is not available, not 'Internal server error'."""
    payload = client.get("/__contract/not-implemented").json()
    assert payload["status"] == 501 and payload["code"] == "not_implemented"
    assert payload["title"] == "Not implemented"
    assert "not available" in payload["detail"]
    assert "internal" not in (payload["title"] + payload["detail"]).lower()


def test_service_unavailable_has_its_own_title_and_hides_detail(client):
    payload = client.get("/__contract/unavailable").json()
    assert payload["status"] == 503 and payload["title"] == "Service unavailable"
    assert "temporarily unavailable" in payload["detail"]
    assert "hunter2" not in repr(payload)


def test_exported_error_code_file_matches_the_registry():
    """The frontend copies app/core/error_codes.json; it must never drift from app/core/problem.py."""
    from scripts.export_error_codes import TARGET, render

    assert TARGET.read_text(encoding="utf-8").replace("\r\n", "\n") == render(), (
        "run `python -m scripts.export_error_codes` and copy app/core/error_codes.json to the frontend"
    )
