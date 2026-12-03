from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from app.workers.metrics_exporter import make_handler


def _start_server(directory: Path) -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(directory))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_exporter_reads_fresh_snapshots_without_writing_to_the_directory(tmp_path):
    snapshot = {
        "time": time.time(),
        "counters": [["savegeo_http_requests_total", [["route", "/api/ready"]], 3]],
    }
    (tmp_path / "proc-api-1.json").write_text(json.dumps(snapshot), encoding="utf-8")
    server, thread = _start_server(tmp_path)
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/metrics")
        with urllib.request.urlopen(request, timeout=3) as response:
            payload = response.read().decode("utf-8")
            assert response.status == 200
            assert response.headers["Cache-Control"] == "no-store"
        assert 'savegeo_http_requests_total{route="/api/ready"} 3' in payload
        assert sorted(path.name for path in tmp_path.iterdir()) == ["proc-api-1.json"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_exporter_health_is_simple_and_other_paths_are_not_served(tmp_path):
    server, thread = _start_server(tmp_path)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/healthz", timeout=3) as response:
            assert response.status == 200
            assert response.read() == b"ok"
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/metrics/private", timeout=3)
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
        else:
            raise AssertionError("Exporter served a non-metrics route")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
