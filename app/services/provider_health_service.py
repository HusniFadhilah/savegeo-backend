"""Live, free, read-only checks of the data providers (finding C-12).

Each check makes the smallest request that proves the provider is reachable and, where a
credential exists, that the credential is accepted. None of them reads data products, runs
an analysis, spends AI tokens, or consumes a metered transaction:

* Earth Engine: evaluates the constant ``1`` on the already initialized client.
* Planetary Computer and Copernicus STAC: ``GET`` the catalog root.
* NASA FIRMS: the ``mapkey_status`` endpoint, which reports key validity only.
* Chloris: ``GET`` the API base URL (reachability only) and the configuration state.
* Airbus OneAtlas: requests an access token with the API key (issuing a token is free).

Results never contain a key, token, URL with a key, or an upstream error body.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app.core.public_http import public_http
from app.core.config import get_settings

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0
CACHE_SECONDS = 30.0
STATUSES = {"ok", "unconfigured", "auth_failed", "rate_limited", "timeout", "unreachable", "http_error", "invalid_response"}
STAC_ENDPOINTS = {
    "planetary_computer_stac": "https://planetarycomputer.microsoft.com/api/stac/v1/",
    "copernicus_stac": "https://stac.dataspace.copernicus.eu/v1/",
}

_cache_lock = threading.Lock()
_cache: tuple[float, dict[str, dict[str, Any]]] | None = None


def _result(provider: str, status: str, started: float, **extra: Any) -> dict[str, Any]:
    assert status in STATUSES, status
    return {"provider": provider, "status": status, "latency_ms": round((time.perf_counter() - started) * 1000, 1), **extra}


def _classify(status_code: int) -> str:
    if status_code in {401, 403}:
        return "auth_failed"
    if status_code == 429:
        return "rate_limited"
    return "ok" if 200 <= status_code < 300 else "http_error"


def _get(url: str) -> Any:
    return public_http.get(url, timeout=(5, TIMEOUT_SECONDS), headers={"User-Agent": "SAVEGEO/1.0 (provider health)", "Accept": "application/json"},
                           max_bytes=1024 * 1024)


def _failure(provider: str, started: float, exc: Exception) -> dict[str, Any]:
    # Only the exception class is reported: request errors can embed the URL, which may hold a key.
    name = type(exc).__name__
    return _result(provider, "timeout" if "Timeout" in name else "unreachable", started, error=name)


def check_stac(provider: str) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        response = _get(STAC_ENDPOINTS[provider])
    except Exception as exc:  # noqa: BLE001
        return _failure(provider, started, exc)
    status = _classify(response.status_code)
    if status == "ok":
        try:
            body = response.json()
        except ValueError:
            return _result(provider, "invalid_response", started)
        if not isinstance(body, dict) or "stac_version" not in body:
            return _result(provider, "invalid_response", started)
    return _result(provider, status, started)


def check_firms() -> dict[str, Any]:
    started = time.perf_counter()
    settings = get_settings()
    key = str(settings.nasa_firms_map_key or "").strip()
    if not key:
        return _result("nasa_firms", "unconfigured", started)
    from app.services import firms_service

    try:
        url = f"{firms_service._base_url()}/mapserver/mapkey_status/?MAP_KEY={key}"
        response = _get(url)
    except Exception as exc:  # noqa: BLE001
        return _failure("nasa_firms", started, exc)
    text = response.text.lower() if response.status_code == 200 else ""
    if response.status_code == 200 and ("invalid" in text and "key" in text):
        return _result("nasa_firms", "auth_failed", started)
    if response.status_code == 200 and "transaction" not in text and "limit" not in text:
        return _result("nasa_firms", "invalid_response", started)
    return _result("nasa_firms", _classify(response.status_code), started)


def check_chloris() -> dict[str, Any]:
    started = time.perf_counter()
    from app.services import chloris_service

    status = chloris_service.chloris_config_status()
    licensed = bool(status["has_organization_id"] and (status["has_id_token"] or status["has_refresh_token"]))
    configured = licensed or bool(status["has_data_path"] or status["has_direct_download_url"])
    extra = {"licensed_api_configured": licensed, "public_fallback_available": bool(status["has_planetary_computer_fallback"])}
    if not configured:
        return _result("chloris", "unconfigured" if not extra["public_fallback_available"] else "ok", started,
                       note="public Planetary Computer fallback only", **extra)
    if not licensed:
        return _result("chloris", "ok", started, note="local or direct data path; no API call needed", **extra)
    try:
        response = _get(str(status["base_url"]))
    except Exception as exc:  # noqa: BLE001
        return {**_failure("chloris", started, exc), **extra}
    return _result("chloris", "ok" if response.status_code < 500 else "http_error", started,
                   note="reachability only; the licensed token is not exercised", **extra)


def check_oneatlas() -> dict[str, Any]:
    started = time.perf_counter()
    from app.services import oneatlas_imagery_service as oneatlas

    if not oneatlas._configuration().api_key:
        return _result("oneatlas", "unconfigured", started)
    try:
        oneatlas._get_token()
    except Exception as exc:  # noqa: BLE001
        message = str(exc).lower()
        if "401/403" in message or "authentication failed" in message:
            return _result("oneatlas", "auth_failed", started)
        if "429" in message or "rate limited" in message:
            return _result("oneatlas", "rate_limited", started)
        return _failure("oneatlas", started, exc)
    return _result("oneatlas", "ok", started)


def check_earth_engine(initialized: bool) -> dict[str, Any]:
    started = time.perf_counter()
    if not initialized:
        return _result("earth_engine", "unconfigured", started, note="Earth Engine is not initialized on this server")
    try:
        import ee

        value = ee.Number(1).getInfo()
    except Exception as exc:  # noqa: BLE001
        return _failure("earth_engine", started, exc)
    return _result("earth_engine", "ok" if value == 1 else "invalid_response", started)


def check_all(*, earth_engine_initialized: bool, force: bool = False,
              checks: dict[str, Callable[[], dict[str, Any]]] | None = None) -> dict[str, dict[str, Any]]:
    """Run every check concurrently; results are cached for ``CACHE_SECONDS`` to protect the providers."""
    global _cache
    now = time.monotonic()
    with _cache_lock:
        if not force and checks is None and _cache and now - _cache[0] < CACHE_SECONDS:
            return {key: dict(value) for key, value in _cache[1].items()}
    jobs = checks or {
        "earth_engine": lambda: check_earth_engine(earth_engine_initialized),
        "planetary_computer_stac": lambda: check_stac("planetary_computer_stac"),
        "copernicus_stac": lambda: check_stac("copernicus_stac"),
        "nasa_firms": check_firms,
        "chloris": check_chloris,
        "oneatlas": check_oneatlas,
    }
    results: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(job) for name, job in jobs.items()}
        for name, future in futures.items():
            try:
                results[name] = future.result(timeout=TIMEOUT_SECONDS * 3)
            except Exception as exc:  # noqa: BLE001 - one broken check must not hide the others
                logger.warning("provider health check %s crashed: %s", name, type(exc).__name__)
                results[name] = {"provider": name, "status": "unreachable", "latency_ms": None, "error": type(exc).__name__}
    if checks is None:
        with _cache_lock:
            _cache = (time.monotonic(), results)
    return {key: dict(value) for key, value in results.items()}
