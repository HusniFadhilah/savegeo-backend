"""Read-only Prometheus endpoint for process snapshots shared in ``METRICS_DIR``."""
from __future__ import annotations

import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from app.core import observability

LOGGER = logging.getLogger("savegeo.metrics-exporter")
DEFAULT_METRICS_DIR = "/app/var/metrics"
DEFAULT_PORT = 9108


def make_handler(directory: Path) -> type[BaseHTTPRequestHandler]:
    """Create a handler bound to the shared snapshot directory."""

    class MetricsHandler(BaseHTTPRequestHandler):
        server_version = "SaveGeoMetrics/1.0"

        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            path = urlsplit(self.path).path
            if path == "/healthz":
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
                return
            if path != "/metrics":
                self.send_error(404)
                return

            try:
                payload = observability.render_prometheus(
                    observability.aggregate(directory, flush_current=False)
                ).encode("utf-8")
            except OSError:
                LOGGER.exception("Metrics snapshots could not be read")
                self.send_error(503)
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, _format: str, *_args: object) -> None:
            # Avoid writing client-controlled paths or addresses to service logs.
            return

    return MetricsHandler


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    directory = Path(os.getenv("METRICS_DIR", DEFAULT_METRICS_DIR))
    host = os.getenv("METRICS_EXPORTER_HOST", "0.0.0.0")
    port = int(os.getenv("METRICS_EXPORTER_PORT", str(DEFAULT_PORT)))
    if not 1 <= port <= 65535:
        raise ValueError("METRICS_EXPORTER_PORT must be between 1 and 65535")

    server = ThreadingHTTPServer((host, port), make_handler(directory))
    server.daemon_threads = True
    LOGGER.info("Prometheus exporter listening on the private application network")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        LOGGER.info("Prometheus exporter stopping")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
