"""Free read-only provider checks report state without leaking keys or upstream bodies (finding C-12)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import requests

from app.services import provider_health_service as health

KEY = "-".join(("canary", "firms", "0f9e8d7c"))  # built at runtime: not a real credential


class _Response:
    def __init__(self, status=200, body="", payload=None):
        self.status_code, self.text = status, body
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(health, "_cache", None)


def _serve(monkeypatch, responder):
    seen = []

    def fake_get(url, **_kwargs):
        seen.append(url)
        value = responder(url)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(health.public_http, "get", fake_get)
    return seen


def test_stac_catalog_ok_and_failure_modes(monkeypatch):
    modes = {"ok": _Response(200, payload={"stac_version": "1.0.0"}), "html": _Response(200, "<html>", payload=None),
             "no_version": _Response(200, payload={"type": "x"}), "denied": _Response(403), "limited": _Response(429),
             "down": _Response(503), "timeout": requests.Timeout("slow"), "dns": requests.ConnectionError("nope")}
    expected = {"ok": "ok", "html": "invalid_response", "no_version": "invalid_response", "denied": "auth_failed",
                "limited": "rate_limited", "down": "http_error", "timeout": "timeout", "dns": "unreachable"}
    for name, value in modes.items():
        _serve(monkeypatch, lambda _url, v=value: v)
        assert health.check_stac("planetary_computer_stac")["status"] == expected[name], name


def test_firms_needs_a_key_and_never_reports_it(monkeypatch):
    monkeypatch.setattr(health, "get_settings", lambda: SimpleNamespace(nasa_firms_map_key=""))
    assert health.check_firms()["status"] == "unconfigured"

    monkeypatch.setattr(health, "get_settings", lambda: SimpleNamespace(nasa_firms_map_key=KEY))
    monkeypatch.setattr("app.services.firms_service._base_url", lambda: "https://firms.modaps.eosdis.nasa.gov")
    seen = _serve(monkeypatch, lambda _url: _Response(200, "transaction limit 5000, current_transactions 3"))
    result = health.check_firms()
    assert result["status"] == "ok" and seen[0].endswith(f"MAP_KEY={KEY}")
    assert KEY not in json.dumps(result)

    _serve(monkeypatch, lambda _url: _Response(200, "Invalid MAP_KEY."))
    assert health.check_firms()["status"] == "auth_failed"
    _serve(monkeypatch, lambda _url: requests.ConnectionError(f"failed for https://x/{KEY}"))
    failed = health.check_firms()
    assert failed["status"] == "unreachable" and KEY not in json.dumps(failed)


def test_oneatlas_distinguishes_missing_rejected_and_working_keys(monkeypatch):
    from app.services import oneatlas_imagery_service as oneatlas
    from app.services.gee_common import AnalysisError

    monkeypatch.setattr(oneatlas, "_configuration", lambda *_a: SimpleNamespace(api_key="", workspace_id=""))
    assert health.check_oneatlas()["status"] == "unconfigured"
    monkeypatch.setattr(oneatlas, "_configuration", lambda *_a: SimpleNamespace(api_key="k", workspace_id=""))
    for error, status in ((AnalysisError("OneAtlas authentication failed (401/403). Check key.", 503), "auth_failed"),
                          (AnalysisError("OneAtlas authentication is rate limited (429). Retry later.", 429), "rate_limited"),
                          (AnalysisError("Could not authenticate with OneAtlas. Check network.", 502), "unreachable")):
        monkeypatch.setattr(oneatlas, "_get_token", lambda *_a, e=error: (_ for _ in ()).throw(e))
        assert health.check_oneatlas()["status"] == status
    monkeypatch.setattr(oneatlas, "_get_token", lambda *_a: "token-value-must-not-appear")
    result = health.check_oneatlas()
    assert result["status"] == "ok" and "token-value" not in json.dumps(result)


def test_chloris_reports_configuration_and_reachability(monkeypatch):
    from app.services import chloris_service

    base = {"base_url": "https://api.example", "has_organization_id": False, "has_id_token": False, "has_refresh_token": False,
            "has_data_path": False, "has_direct_download_url": False, "has_planetary_computer_fallback": False}
    monkeypatch.setattr(chloris_service, "chloris_config_status", lambda: dict(base))
    assert health.check_chloris()["status"] == "unconfigured"
    monkeypatch.setattr(chloris_service, "chloris_config_status", lambda: {**base, "has_planetary_computer_fallback": True})
    assert health.check_chloris()["public_fallback_available"] is True
    licensed = {**base, "has_organization_id": True, "has_id_token": True}
    monkeypatch.setattr(chloris_service, "chloris_config_status", lambda: dict(licensed))
    _serve(monkeypatch, lambda _url: _Response(200))
    assert health.check_chloris()["status"] == "ok"
    _serve(monkeypatch, lambda _url: _Response(502))
    assert health.check_chloris()["status"] == "http_error"
    _serve(monkeypatch, lambda _url: requests.Timeout("slow"))
    assert health.check_chloris()["status"] == "timeout"


def test_earth_engine_check_follows_initialization(monkeypatch):
    assert health.check_earth_engine(False)["status"] == "unconfigured"
    import ee

    monkeypatch.setattr(ee, "Number", lambda value: SimpleNamespace(getInfo=lambda: value))
    assert health.check_earth_engine(True)["status"] == "ok"
    monkeypatch.setattr(ee, "Number", lambda value: SimpleNamespace(getInfo=lambda: (_ for _ in ()).throw(RuntimeError("quota"))))
    assert health.check_earth_engine(True)["status"] == "unreachable"


def test_check_all_survives_one_crashing_check_and_caches(monkeypatch):
    calls = {"n": 0}

    def fine():
        calls["n"] += 1
        return {"provider": "a", "status": "ok", "latency_ms": 1.0}

    def broken():
        raise RuntimeError("boom with secret-looking text")

    results = health.check_all(earth_engine_initialized=False, checks={"a": fine, "b": broken})
    assert results["a"]["status"] == "ok" and results["b"]["status"] == "unreachable"
    assert "secret-looking" not in json.dumps(results)

    stubs = {name: (lambda n=name: {"provider": n, "status": "ok", "latency_ms": 0.0}) for name in
             ("earth_engine", "planetary_computer_stac", "copernicus_stac", "nasa_firms", "chloris", "oneatlas")}
    monkeypatch.setattr(health, "check_earth_engine", lambda _i: stubs["earth_engine"]())
    monkeypatch.setattr(health, "check_stac", lambda p: stubs[p]())
    monkeypatch.setattr(health, "check_firms", stubs["nasa_firms"])
    monkeypatch.setattr(health, "check_chloris", stubs["chloris"])
    monkeypatch.setattr(health, "check_oneatlas", stubs["oneatlas"])
    first = health.check_all(earth_engine_initialized=True)
    assert set(first) == set(stubs)
    monkeypatch.setattr(health, "check_firms", lambda: pytest.fail("cached result expected"))
    assert health.check_all(earth_engine_initialized=True) == first
