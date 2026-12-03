from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts.check_production_observability import (
    ObservabilityCheckError,
    verify_production_observability,
)


TRACE_ID = "a" * 32


class _TelemetryStub(BaseHTTPRequestHandler):
    trace_available = True
    fallback_available = True

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/api/ready":
            self.send_response(200)
            self.send_header("traceparent", f"00-{TRACE_ID}-{'b' * 16}-01")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
            return

        parsed = urlsplit(self.path)
        if parsed.path == "/api/v1/query":
            query = parse_qs(parsed.query).get("query", [""])[0]
            value = "1" if (
                query.startswith("up{")
                or query.startswith("sum(")
                or (query.startswith("savegeo_fallback_total{") and self.fallback_available)
            ) else "0"
            self._json({"status": "success", "data": {"result": [{"value": [0, value]}]}})
            return

        if parsed.path == f"/api/v3/traces/{TRACE_ID}":
            spans = [{"traceId": TRACE_ID}] if self.trace_available else []
            self._json({"result": {"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]}})
            return

        self.send_error(404)

    def _json(self, payload: dict[str, object]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: object) -> None:
        return


def test_production_check_requires_the_fresh_trace_and_scraped_metrics():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TelemetryStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        verify_production_observability(
            api_url=f"{base}/api/ready",
            prometheus_url=base,
            jaeger_url=base,
            timeout_seconds=1,
            poll_interval=0.1,
            require_fallback_probe=True,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_production_check_rejects_an_empty_trace_response():
    missing_trace_handler = type("MissingTraceStub", (_TelemetryStub,), {"trace_available": False})
    server = ThreadingHTTPServer(("127.0.0.1", 0), missing_trace_handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with pytest.raises(ObservabilityCheckError, match="did not become visible"):
            verify_production_observability(
                api_url=f"{base}/api/ready",
                prometheus_url=base,
                jaeger_url=base,
                timeout_seconds=0.1,
                poll_interval=0.1,
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_production_check_rejects_a_missing_fallback_metric():
    missing_fallback_handler = type("MissingFallbackStub", (_TelemetryStub,), {"fallback_available": False})
    server = ThreadingHTTPServer(("127.0.0.1", 0), missing_fallback_handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with pytest.raises(ObservabilityCheckError, match="fallback metric"):
            verify_production_observability(
                api_url=f"{base}/api/ready",
                prometheus_url=base,
                jaeger_url=base,
                timeout_seconds=0.1,
                poll_interval=0.1,
                require_fallback_probe=True,
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
