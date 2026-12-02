"""Every outbound call is counted by host, and spans reach an OTLP collector (finding C-10)."""
from __future__ import annotations

import asyncio
import http.server
import json
import threading

import httpx
import pytest
import requests
import urllib3

from app.core import observability, outbound_telemetry, tracing


class _Handler(http.server.BaseHTTPRequestHandler):
    received: list[dict] = []
    status = 200

    def do_GET(self):  # noqa: N802
        self.send_response(self.status)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self):  # noqa: N802
        _Handler.received.append({"path": self.path, "body": json.loads(self.rfile.read(int(self.headers["Content-Length"])))})
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):  # noqa: D401
        return


@pytest.fixture
def server():
    _Handler.received = []
    _Handler.status = 200
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()


@pytest.fixture(autouse=True)
def _installed():
    outbound_telemetry.install()
    observability.METRICS.reset()
    yield
    tracing.shutdown()


def _count(integration: str, outcome: str) -> float:
    wanted = [["integration", integration], ["outcome", outcome]]
    return sum(value for name, labels, value in observability.METRICS.snapshot()
               if name == "savegeo_outbound_requests_total" and labels == wanted)


def test_requests_calls_are_counted_by_host_and_outcome(server):
    base = f"http://127.0.0.1:{server.server_port}"
    assert requests.get(base + "/a?token=secret", timeout=5).status_code == 200
    _Handler.status = 503
    assert requests.get(base + "/b", timeout=5).status_code == 503
    _Handler.status = 404
    requests.get(base + "/c", timeout=5)
    assert _count("ip_address", "ok") == 1 and _count("ip_address", "error") == 1 and _count("ip_address", "client_error") == 1
    labels = json.dumps(observability.METRICS.snapshot())
    assert "secret" not in labels and "/a" not in labels  # no path or query in metrics


def test_httpx_sync_and_async_calls_are_counted(server):
    base = f"http://127.0.0.1:{server.server_port}"
    httpx.get(base + "/x", timeout=5)

    async def run():
        async with httpx.AsyncClient(timeout=5) as client:
            await client.get(base + "/y")

    asyncio.run(run())
    assert _count("ip_address", "ok") == 2


def test_connection_failure_counts_as_error():
    with pytest.raises(requests.RequestException):
        requests.get("http://127.0.0.1:9/", timeout=1)
    assert _count("ip_address", "error") == 1


def test_integration_names_are_aliased_and_bounded():
    assert outbound_telemetry.integration_for_host("api.openai.com") == "ai_openai"
    assert outbound_telemetry.integration_for_host("earthengine.googleapis.com") == "earth_engine"
    assert outbound_telemetry.integration_for_host("tiles.example.co.id") == "example.co.id"
    outbound_telemetry._known.clear()
    names = {outbound_telemetry.integration_for_host(f"h{i}.tenant{i}.example") for i in range(200)}
    assert len(names) <= outbound_telemetry.MAX_INTEGRATIONS + 1
    assert outbound_telemetry.OVERFLOW in names
    outbound_telemetry._known.clear()


def test_retries_inside_one_pool_call_count_once(server):
    """urllib3 follows same-host redirects by re-entering urlopen; that is one logical call."""
    import urllib3

    class Redirect(_Handler):
        def do_GET(self):  # noqa: N802
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/end")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                super().do_GET()

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        pool = urllib3.HTTPConnectionPool("127.0.0.1", httpd.server_port)
        assert pool.urlopen("GET", "/start", redirect=True).status == 200
    finally:
        httpd.shutdown()
    assert _count("ip_address", "ok") == 1


def test_trace_export_reaches_a_collector_with_safe_attributes(server):
    assert tracing.configure("savegeo-test", {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                                               "OTEL_EXPORTER_OTLP_HEADERS": "x-api-key=abc, bad header=1"})
    token = observability.trace_id_var.set("a" * 32)
    try:
        with tracing.span("HTTP GET", "server", {"http.route": "/api/x"}):
            httpx.get(f"http://127.0.0.1:{server.server_port}/private?secret=1", timeout=5)
    finally:
        observability.trace_id_var.reset(token)
    deadline = __import__("time").time() + 10
    while not _Handler.received and __import__("time").time() < deadline:
        __import__("time").sleep(0.1)
    assert _Handler.received and _Handler.received[0]["path"] == "/v1/traces"
    spans = _Handler.received[0]["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert {span["traceId"] for span in spans} == {"a" * 32}
    server_span = next(span for span in spans if span["kind"] == 2)
    client_span = next(span for span in spans if span["kind"] == 3)
    assert client_span["parentSpanId"] == server_span["spanId"]
    assert "secret" not in json.dumps(spans) and "/private" not in json.dumps(spans)


def test_tracing_is_inert_without_an_endpoint_and_rejects_bad_ones():
    assert tracing.configure("x", {}) is False
    assert tracing.configure("x", {"OTEL_EXPORTER_OTLP_ENDPOINT": "file:///etc/passwd"}) is False
    assert tracing.enabled() is False
    with tracing.span("noop") as extra:
        extra["k"] = 1
    assert tracing.parse_headers("a=1,b,c=2\nInjected: y,d e=3") == {"a": "1"}


def test_full_queue_drops_instead_of_blocking():
    exporter = tracing._Exporter("http://127.0.0.1:9", "x", {})
    for _ in range(tracing.QUEUE_SIZE + 5):
        exporter.submit({"spanId": "1"})
    dropped = [value for name, _l, value in observability.METRICS.snapshot() if name == "savegeo_trace_spans_dropped_total"]
    assert dropped == [5.0]


def test_pinned_pool_is_named_after_the_provider_not_its_ip_address():
    """public_http connects to a resolved IP and keeps the provider name in server_hostname."""
    pool = urllib3.HTTPSConnectionPool("203.0.113.7", port=443, server_hostname="api.openai.com", assert_hostname="api.openai.com")
    assert outbound_telemetry.pool_hostname(pool) == "api.openai.com"
    assert outbound_telemetry.integration_for_host(outbound_telemetry.pool_hostname(pool)) == "ai_openai"
    plain = urllib3.HTTPConnectionPool("planetarycomputer.microsoft.com", port=80)
    assert outbound_telemetry.integration_for_host(outbound_telemetry.pool_hostname(plain)) == "planetary_computer_stac"
    bare = urllib3.HTTPConnectionPool("203.0.113.7", port=80)
    assert outbound_telemetry.integration_for_host(outbound_telemetry.pool_hostname(bare)) == "ip_address"
