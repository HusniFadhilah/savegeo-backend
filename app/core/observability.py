"""Metrics, trace context, and structured logs without an external collector (finding C-10).

* Counters and duration sums are kept per process and flushed to ``var/metrics`` so
  every Uvicorn worker contributes; ``render_prometheus`` aggregates the fresh files.
* ``traceparent`` (W3C Trace Context) is accepted or generated per request, kept in a
  context variable, echoed on the response, and written on every log line, so one
  request can be followed across the API, workers, and provider calls.
* ``LOG_FORMAT=json`` switches the root handler to one JSON object per line.

Labels are always bounded: HTTP metrics use the matched route template, never the raw
path, and integration/fallback labels come from fixed identifiers in code.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
trace_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)

_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
_LABEL_SAFE = re.compile(r"[^a-zA-Z0-9_./:{}-]")
METRICS_DIR_ENV = "METRICS_DIR"
FLUSH_INTERVAL_SECONDS = 10.0
STALE_AFTER_SECONDS = 180.0

Labels = tuple[tuple[str, str], ...]


def clean_label(value: object, limit: int = 80) -> str:
    return _LABEL_SAFE.sub("_", str(value))[:limit] or "unknown"


def parse_traceparent(header: str | None) -> str | None:
    """Return the trace id of a valid, non-zero W3C ``traceparent`` header."""
    match = _TRACEPARENT.fullmatch((header or "").strip().lower())
    if not match or set(match.group(1)) == {"0"} or set(match.group(2)) == {"0"}:
        return None
    return match.group(1)


def new_trace_id() -> str:
    return secrets.token_hex(16)


def format_traceparent(trace_id: str) -> str:
    return f"00-{trace_id}-{secrets.token_hex(8)}-01"


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, Labels], float] = {}
        self._last_flush = 0.0

    def inc(self, name: str, labels: Mapping[str, object], amount: float = 1.0) -> None:
        key = (name, tuple(sorted((k, clean_label(v)) for k, v in labels.items())))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + amount
        self._maybe_flush()

    def snapshot(self) -> list[list[Any]]:
        with self._lock:
            return [[name, [list(pair) for pair in labels], value] for (name, labels), value in self._counters.items()]

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._last_flush = 0.0

    def _directory(self) -> Path | None:
        configured = os.getenv(METRICS_DIR_ENV)
        return Path(configured) if configured else None

    def _maybe_flush(self) -> None:
        if self._directory() is None or time.monotonic() - self._last_flush < FLUSH_INTERVAL_SECONDS:
            return
        self.flush()

    def flush(self) -> None:
        directory = self._directory()
        if directory is None:
            return
        self._last_flush = time.monotonic()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"proc-{clean_label(socket.gethostname())}-{os.getpid()}.json"
            temporary = target.with_suffix(".tmp")
            temporary.write_text(json.dumps({"time": time.time(), "counters": self.snapshot()}), encoding="utf-8")
            temporary.replace(target)
        except OSError:
            logging.getLogger(__name__).warning("Metrics snapshot could not be written")


METRICS = Metrics()


def record_http(method: str, route: str, status: int, seconds: float) -> None:
    labels = {"method": method, "route": route, "status_class": f"{status // 100}xx"}
    METRICS.inc("savegeo_http_requests_total", labels)
    METRICS.inc("savegeo_http_request_duration_seconds_sum", {"route": route}, seconds)
    METRICS.inc("savegeo_http_request_duration_seconds_count", {"route": route})


def record_fallback(integration: str, reason: str) -> None:
    """Count one use of a degraded path (secondary provider, cached copy, default answer)."""
    METRICS.inc("savegeo_fallback_total", {"integration": integration, "reason": reason})
    logging.getLogger("savegeo.integration").warning(
        "fallback used", extra={"event": "fallback", "integration": integration, "reason": reason}
    )


@contextmanager
def track_integration(integration: str) -> Iterator[None]:
    """Time one outbound call and count its outcome (``ok`` or ``error``)."""
    started = time.perf_counter()
    outcome = "ok"
    try:
        yield
    except BaseException:
        outcome = "error"
        raise
    finally:
        seconds = time.perf_counter() - started
        METRICS.inc("savegeo_integration_calls_total", {"integration": integration, "outcome": outcome})
        METRICS.inc("savegeo_integration_duration_seconds_sum", {"integration": integration}, seconds)
        logging.getLogger("savegeo.integration").info(
            "integration call", extra={"event": "integration_call", "integration": integration,
                                       "outcome": outcome, "duration_ms": round(seconds * 1000, 1)},
        )


def aggregate(directory: Path, *, now: float | None = None, flush_current: bool = True) -> dict[tuple[str, Labels], float]:
    """Sum fresh process snapshots; optionally flush the current process first."""
    if flush_current:
        METRICS.flush()
    moment = time.time() if now is None else now
    totals: dict[tuple[str, Labels], float] = {}
    for path in sorted(directory.glob("proc-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if moment - float(data["time"]) > STALE_AFTER_SECONDS:
                continue
            for name, labels, value in data["counters"]:
                key = (str(name), tuple((str(k), str(v)) for k, v in labels))
                totals[key] = totals.get(key, 0.0) + float(value)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return totals


def render_prometheus(totals: dict[tuple[str, Labels], float]) -> str:
    lines: list[str] = []
    seen: set[str] = set()
    for (name, labels), value in sorted(totals.items()):
        if name not in seen:
            seen.add(name)
            lines.append(f"# TYPE {name} counter")
        rendered = ",".join(f'{k}="{v}"' for k, v in labels)
        lines.append(f"{name}{{{rendered}}} {value:g}" if rendered else f"{name} {value:g}")
    return "\n".join(lines) + "\n"


def collect() -> dict[tuple[str, Labels], float]:
    """Totals across processes when ``METRICS_DIR`` is set, otherwise this process only."""
    configured = os.getenv(METRICS_DIR_ENV)
    if configured:
        return aggregate(Path(configured))
    return {(name, tuple((str(k), str(v)) for k, v in labels)): float(value) for name, labels, value in METRICS.snapshot()}


class JsonFormatter(logging.Formatter):
    """One JSON object per line, carrying the request and trace ids."""

    _EXTRA = ("event", "integration", "reason", "outcome", "duration_ms")

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": request_id_var.get(),
            "trace_id": trace_id_var.get(),
        }
        for key in self._EXTRA:
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            payload["exception"] = record.exc_text
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(log_format: str | None = None) -> None:
    """Install the JSON formatter on root handlers when ``LOG_FORMAT=json``."""
    if (log_format if log_format is not None else os.getenv("LOG_FORMAT", "")).strip().lower() != "json":
        return
    formatter = JsonFormatter()
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
