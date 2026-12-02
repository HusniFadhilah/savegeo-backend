"""Optional central trace export over OTLP/HTTP JSON (finding C-10).

Spans are created only when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set. Without a collector
nothing is queued, so the module costs one attribute lookup per call. The exporter uses
the standard library (``urllib.request``) so its own traffic never passes through the
outbound instrumentation, and it never blocks request handling: spans go to a bounded
queue, a daemon thread ships batches, and overflow or failures only increment counters.

Span attributes are limited to values the service already exposes as metric labels (route
template, method, status class, integration name). URLs, query strings, headers, request
bodies, and user identifiers are never attached.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import queue
import secrets
import threading
import time
import urllib.request
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

from app.core import observability

logger = logging.getLogger("savegeo.tracing")

span_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("span_id", default=None)

QUEUE_SIZE = 2048
BATCH_SIZE = 64
FLUSH_SECONDS = 2.0
EXPORT_TIMEOUT_SECONDS = 5.0
_KIND = {"internal": 1, "server": 2, "client": 3}
_HEADER_NAME_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")


class _Exporter:
    def __init__(self, endpoint: str, service_name: str, headers: Mapping[str, str]) -> None:
        self.url = endpoint.rstrip("/") + "/v1/traces"
        self.service_name = service_name
        self.headers = {"Content-Type": "application/json", **headers}
        self.queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=QUEUE_SIZE)
        self.thread = threading.Thread(target=self._run, name="otlp-exporter", daemon=True)
        self.stopping = threading.Event()

    def start(self) -> None:
        self.thread.start()

    def submit(self, span: dict[str, Any]) -> None:
        try:
            self.queue.put_nowait(span)
        except queue.Full:
            observability.METRICS.inc("savegeo_trace_spans_dropped_total", {"reason": "queue_full"})

    def _run(self) -> None:
        while not self.stopping.is_set():
            batch = self._drain()
            if batch:
                self.export(batch)

    def _drain(self) -> list[dict[str, Any]]:
        batch: list[dict[str, Any]] = []
        deadline = time.monotonic() + FLUSH_SECONDS
        while len(batch) < BATCH_SIZE and (remaining := deadline - time.monotonic()) > 0:
            try:
                batch.append(self.queue.get(timeout=remaining))
            except queue.Empty:
                break
        return batch

    def payload(self, batch: list[dict[str, Any]]) -> dict[str, Any]:
        return {"resourceSpans": [{
            "resource": {"attributes": [_attr("service.name", self.service_name)]},
            "scopeSpans": [{"scope": {"name": "savegeo"}, "spans": batch}],
        }]}

    def export(self, batch: list[dict[str, Any]]) -> bool:
        body = json.dumps(self.payload(batch)).encode("utf-8")
        request = urllib.request.Request(self.url, data=body, headers=self.headers, method="POST")  # noqa: S310 - operator-set endpoint
        try:
            with urllib.request.urlopen(request, timeout=EXPORT_TIMEOUT_SECONDS) as response:  # noqa: S310  # nosec B310 - scheme checked in configure()
                ok = 200 <= response.status < 300
        except Exception as exc:  # noqa: BLE001 - tracing must never affect the service
            logger.warning("Trace export failed: %s", type(exc).__name__)
            ok = False
        observability.METRICS.inc(
            "savegeo_trace_spans_exported_total" if ok else "savegeo_trace_spans_dropped_total",
            {} if ok else {"reason": "export_failed"}, float(len(batch)),
        )
        return ok


_exporter: _Exporter | None = None


def _attr(key: str, value: object) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)[:200]}}


def parse_headers(raw: str | None) -> dict[str, str]:
    """``OTEL_EXPORTER_OTLP_HEADERS`` (``k=v,k2=v2``); malformed pairs are skipped."""
    headers: dict[str, str] = {}
    for pair in (raw or "").split(","):
        name, separator, value = pair.partition("=")
        name, value = name.strip(), value.strip()
        if separator and name and set(name) <= _HEADER_NAME_OK and "\n" not in value and "\r" not in value:
            headers[name] = value
    return headers


def configure(service_name: str, environ: Mapping[str, str] | None = None) -> bool:
    """Start the exporter when an endpoint is configured; returns whether tracing is on."""
    global _exporter
    env = os.environ if environ is None else environ
    endpoint = (env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()
    if not endpoint:
        return False
    parts = urlsplit(endpoint)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        logger.warning("OTEL_EXPORTER_OTLP_ENDPOINT ignored: not an http(s) URL")
        return False
    if _exporter is not None:
        return True
    _exporter = _Exporter(endpoint, env.get("OTEL_SERVICE_NAME") or service_name,
                          parse_headers(env.get("OTEL_EXPORTER_OTLP_HEADERS")))
    _exporter.start()
    return True


def enabled() -> bool:
    return _exporter is not None


def shutdown() -> None:
    global _exporter
    exporter, _exporter = _exporter, None
    if exporter is not None:
        exporter.stopping.set()


@contextmanager
def span(name: str, kind: str = "internal", attributes: Mapping[str, object] | None = None) -> Iterator[dict[str, Any]]:
    """Record one span under the current trace; a no-op yielding a scratch dict when disabled."""
    exporter = _exporter
    trace_id = observability.trace_id_var.get()
    if exporter is None or not trace_id:
        yield {}
        return
    span_id = secrets.token_hex(8)
    parent = span_id_var.get()
    token = span_id_var.set(span_id)
    extra: dict[str, Any] = {}
    started = time.time_ns()
    error: str | None = None
    try:
        yield extra
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        span_id_var.reset(token)
        merged = {**(attributes or {}), **extra}
        if error:
            merged["error.type"] = error
        record: dict[str, Any] = {
            "traceId": trace_id, "spanId": span_id, "name": name[:120], "kind": _KIND.get(kind, 1),
            "startTimeUnixNano": str(started), "endTimeUnixNano": str(time.time_ns()),
            "attributes": [_attr(key, value) for key, value in merged.items()],
            "status": {"code": 2 if error or merged.get("error") else 1},
        }
        if parent:
            record["parentSpanId"] = parent
        exporter.submit(record)
