"""Count and time every outbound HTTP call without touching each integration (finding C-10).

All provider traffic leaves through one of two transports, so patching them covers the
whole code base, including integrations added later:

* ``urllib3`` connection pools, which ``requests`` and ``app.core.public_http`` use;
* ``httpx`` clients (sync and async), which the AI, STAC, and dMRV code use.

Each call increments ``savegeo_outbound_requests_total{integration,outcome}`` plus the
duration sum and count (the logical-operation counter ``savegeo_integration_calls_total``
from :func:`observability.track_integration` stays separate, so retries are visible). ``outcome`` is ``ok`` (below 400), ``client_error`` (4xx), or ``error``
(5xx, timeout, connection failure). The integration name comes from the target host
only: a known provider alias, otherwise the registrable domain, and past
``MAX_INTEGRATIONS`` distinct names a single ``external_other`` bucket, so a user-supplied
URL cannot grow the label set. Paths, queries, and headers are never recorded.

Earth Engine goes through ``BoundedEarthEngineTransport`` -> ``public_http`` -> urllib3, so
it is counted as ``earth_engine`` without a separate hook.
"""
from __future__ import annotations

import contextvars
import functools
import ipaddress
import os
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from app.core import observability, tracing

logger = logging.getLogger(__name__)

MAX_INTEGRATIONS = 64
OVERFLOW = "external_other"
_SECOND_LEVEL = {"co", "go", "ac", "or", "com", "org", "net", "gov", "edu"}

# Exact host suffix -> stable integration name. Everything else uses the registrable domain.
ALIASES: dict[str, str] = {
    "api.openai.com": "ai_openai",
    "api.anthropic.com": "ai_anthropic",
    "generativelanguage.googleapis.com": "ai_gemini",
    "openrouter.ai": "ai_openrouter",
    "api.deepseek.com": "ai_deepseek",
    "planetarycomputer.microsoft.com": "planetary_computer_stac",
    "stac.dataspace.copernicus.eu": "copernicus_stac",
    "earthengine.googleapis.com": "earth_engine",
    "oauth2.googleapis.com": "google_oauth",
    "app.chloris.earth": "chloris",
    "firms.modaps.eosdis.nasa.gov": "nasa_firms",
    "api.open-meteo.com": "open_meteo",
    "archive-api.open-meteo.com": "open_meteo",
    "nominatim.openstreetmap.org": "nominatim",
    "overpass-api.de": "overpass",
    "overpass.kumi.systems": "overpass",
    "huggingface.co": "huggingface",
    "search.foundation.api.oneatlas.airbus.com": "oneatlas",
    "authenticate.foundation.api.oneatlas.airbus.com": "oneatlas",
    "geoservices.big.go.id": "big_geoservices",
    "landy.mapbiomas.id": "mapbiomas",
    "rest.isric.org": "isric_soilgrids",
}

_reentry: contextvars.ContextVar[bool] = contextvars.ContextVar("outbound_reentry", default=False)
_known: set[str] = set()
_lock = threading.Lock()
_installed = False


def integration_for_host(host: str | None) -> str:
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return OVERFLOW
    for suffix, name in ALIASES.items():
        if host == suffix or host.endswith("." + suffix):
            return _admit(name)
    if _is_ip(host):
        return _admit("ip_address")
    labels = host.split(".")
    if len(labels) >= 3 and labels[-2] in _SECOND_LEVEL:
        domain = ".".join(labels[-3:])
    else:
        domain = ".".join(labels[-2:])
    return _admit(domain)


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _admit(name: str) -> str:
    with _lock:
        if name in _known:
            return name
        if len(_known) >= MAX_INTEGRATIONS:
            return OVERFLOW
        _known.add(name)
        return name


def record_call(integration: str, outcome: str, seconds: float) -> None:
    observability.METRICS.inc("savegeo_outbound_requests_total", {"integration": integration, "outcome": outcome})
    observability.METRICS.inc("savegeo_outbound_request_duration_seconds_sum", {"integration": integration}, seconds)
    observability.METRICS.inc("savegeo_outbound_request_duration_seconds_count", {"integration": integration})


def outcome_for_status(status: int) -> str:
    return "ok" if status < 400 else ("client_error" if status < 500 else "error")


def _timed(host: str | None, method: str, call: Callable[[], Any], status_of: Callable[[Any], int]) -> Any:
    """Run one transport call, recording outcome and a client span; redirects count once."""
    if _reentry.get():
        return call()
    token = _reentry.set(True)
    integration = integration_for_host(host)
    started = time.perf_counter()
    outcome = "error"
    try:
        with tracing.span(f"{method} {integration}", "client", {"integration": integration, "http.method": method}) as extra:
            result = call()
            status = status_of(result)
            outcome = outcome_for_status(status)
            extra["http.status_code"] = status
            extra["error"] = outcome == "error"
            return result
    finally:
        _reentry.reset(token)
        record_call(integration, outcome, time.perf_counter() - started)


def pool_hostname(pool: Any) -> str | None:
    """The provider's name for a urllib3 pool.

    ``app.core.public_http`` connects to a pre-resolved IP address and keeps the real name in
    ``server_hostname`` (for certificate checks). Using ``pool.host`` alone would file every pinned
    call under ``ip_address``; production showed exactly that on 2 December 2026.
    """
    conn_kw = getattr(pool, "conn_kw", None) or {}
    return conn_kw.get("server_hostname") or conn_kw.get("assert_hostname") or getattr(pool, "host", None)


def _patch_urllib3() -> None:
    from urllib3.connectionpool import HTTPConnectionPool

    original = HTTPConnectionPool.urlopen

    @functools.wraps(original)
    def urlopen(self: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        return _timed(pool_hostname(self), str(method).upper(),
                      lambda: original(self, method, url, *args, **kwargs), lambda r: int(getattr(r, "status", 0) or 0))

    HTTPConnectionPool.urlopen = urlopen  # type: ignore[method-assign]


def _patch_httpx() -> None:
    import httpx

    sync_send, async_send = httpx.Client.send, httpx.AsyncClient.send

    @functools.wraps(sync_send)
    def send(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        return _timed(request.url.host, request.method.upper(), lambda: sync_send(self, request, *args, **kwargs),
                      lambda r: int(r.status_code))

    @functools.wraps(async_send)
    async def asend(self: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        integration = integration_for_host(request.url.host)
        started = time.perf_counter()
        outcome = "error"
        with tracing.span(f"{request.method.upper()} {integration}", "client",
                          {"integration": integration, "http.method": request.method.upper()}) as extra:
            try:
                result = await async_send(self, request, *args, **kwargs)
                outcome = outcome_for_status(int(result.status_code))
                extra["http.status_code"] = int(result.status_code)
                extra["error"] = outcome == "error"
                return result
            finally:
                record_call(integration, outcome, time.perf_counter() - started)

    httpx.Client.send = send  # type: ignore[method-assign]
    httpx.AsyncClient.send = asend  # type: ignore[method-assign]


def install() -> bool:
    """Patch both transports once per process; safe to call repeatedly."""
    global _installed
    if _installed or os.getenv("OUTBOUND_TELEMETRY", "1").strip().lower() in {"0", "false", "off", "no"}:
        return False
    _patch_urllib3()
    _patch_httpx()
    _installed = True
    return True
