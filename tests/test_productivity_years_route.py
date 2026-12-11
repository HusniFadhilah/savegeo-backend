"""GET /carbon/extensions/productivity-years must degrade cleanly when Earth Engine is unreachable."""
from types import SimpleNamespace

import ee
import httplib2
import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import carbon as carbon_routes
from app.services import carbon_extensions, gee_runtime


def _client(*, ee_initialized: bool) -> TestClient:
    app = FastAPI()
    app.include_router(carbon_routes.router)
    app.state.ee_initialized = ee_initialized
    for dependency in carbon_routes.router.dependencies:
        app.dependency_overrides[dependency.dependency] = lambda: None
    app.dependency_overrides[carbon_routes.get_current_app_viewer] = lambda: SimpleNamespace(id=1)
    return TestClient(app)


URL = "/carbon/extensions/productivity-years"


def test_returns_years_from_modis(monkeypatch):
    monkeypatch.setattr(carbon_extensions, "productivity_years", lambda: [2024, 2023])
    with _client(ee_initialized=True) as client:
        response = client.get(URL)
    assert response.status_code == 200
    assert response.json()["years"] == [2024, 2023]


def test_requires_initialized_earth_engine(monkeypatch):
    # require_ee retries initialization per worker; keep it failed so the test
    # does not depend on Earth Engine credentials on this machine.
    monkeypatch.setattr(gee_runtime, "ensure_initialized", lambda _app: False)
    with _client(ee_initialized=False) as client:
        assert client.get(URL).status_code == 503


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("network down"),
        requests.Timeout("slow"),
        ee.EEException("Earth Engine unreachable"),
        httplib2.HttpLib2Error("Bounded Earth Engine HTTPS request failed"),  # raised by pinned_provider_transport
        ConnectionError("reset by peer"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_upstream_failure_is_503_json_not_500(monkeypatch, error):
    def fail():
        raise error

    monkeypatch.setattr(carbon_extensions, "productivity_years", fail)
    with _client(ee_initialized=True) as client:
        response = client.get(URL)
    assert response.status_code == 503
    assert "json" in response.headers["content-type"]
    assert "network down" not in response.text and "unreachable" not in response.text  # no upstream detail leaks
