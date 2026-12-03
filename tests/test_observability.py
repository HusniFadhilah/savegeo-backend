"""Metrics, trace context, and structured logs (finding C-10)."""
from __future__ import annotations

import json
import logging
import time

import pytest
from fastapi.testclient import TestClient

from app.core import observability as obs


@pytest.fixture(autouse=True)
def clean_metrics(monkeypatch, tmp_path):
    monkeypatch.delenv(obs.METRICS_DIR_ENV, raising=False)
    obs.METRICS.reset()
    yield
    obs.METRICS.reset()


def test_traceparent_parsing_accepts_only_valid_non_zero_ids():
    good = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    assert obs.parse_traceparent(good) == "a" * 32
    assert obs.parse_traceparent(good.upper()) == "a" * 32
    for bad in (None, "", "garbage", "00-" + "0" * 32 + "-" + "b" * 16 + "-01",
                "00-" + "a" * 32 + "-" + "0" * 16 + "-01", "00-" + "a" * 31 + "-" + "b" * 16 + "-01"):
        assert obs.parse_traceparent(bad) is None
    assert obs.parse_traceparent(obs.format_traceparent("c" * 32)) == "c" * 32


def test_fallback_and_integration_counters_render_as_prometheus():
    obs.record_fallback("ai_provider", "provider_unavailable")
    obs.record_fallback("ai_provider", "provider_unavailable")
    with obs.track_integration("stac"):
        pass
    with pytest.raises(RuntimeError):
        with obs.track_integration("stac"):
            raise RuntimeError("upstream down")
    text = obs.render_prometheus(obs.collect())
    assert 'savegeo_fallback_total{integration="ai_provider",reason="provider_unavailable"} 2' in text
    assert 'savegeo_integration_calls_total{integration="stac",outcome="ok"} 1' in text
    assert 'savegeo_integration_calls_total{integration="stac",outcome="error"} 1' in text
    assert "upstream down" not in text


def test_labels_are_sanitized():
    obs.record_fallback('bad"label\n{x}', "r")
    text = obs.render_prometheus(obs.collect())
    assert '"' not in text.split("integration=")[1].split('"')[1]
    assert "\n{" not in text


def test_snapshots_from_several_processes_are_summed_and_stale_ones_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv(obs.METRICS_DIR_ENV, str(tmp_path))
    now = time.time()
    entry = lambda value: [["savegeo_fallback_total", [["integration", "x"], ["reason", "y"]], value]]  # noqa: E731
    (tmp_path / "proc-a-1.json").write_text(json.dumps({"time": now, "counters": entry(3)}))
    (tmp_path / "proc-b-1.json").write_text(json.dumps({"time": now, "counters": entry(4)}))
    (tmp_path / "proc-c-1.json").write_text(json.dumps({"time": now - 3600, "counters": entry(100)}))
    (tmp_path / "proc-d-1.json").write_text("not json")
    totals = obs.collect()
    assert totals[("savegeo_fallback_total", (("integration", "x"), ("reason", "y")))] == 7


def test_read_only_exporter_aggregation_does_not_flush_a_snapshot(tmp_path):
    obs.METRICS.inc("savegeo_http_requests_total", {"route": "/api/ready"})
    assert obs.aggregate(tmp_path, flush_current=False) == {}
    assert list(tmp_path.iterdir()) == []


def test_json_formatter_carries_request_and_trace_ids():
    record = logging.LogRecord("t", logging.WARNING, __file__, 1, "hello %s", ("world",), None)
    record.event = "fallback"
    id_token = obs.request_id_var.set("req-1")
    trace_token = obs.trace_id_var.set("t" * 32)
    try:
        payload = json.loads(obs.JsonFormatter().format(record))
    finally:
        obs.request_id_var.reset(id_token)
        obs.trace_id_var.reset(trace_token)
    assert payload["message"] == "hello world" and payload["level"] == "WARNING"
    assert payload["request_id"] == "req-1" and payload["trace_id"] == "t" * 32
    assert payload["event"] == "fallback"


def test_requests_get_a_trace_header_and_are_counted():
    from app.main import app

    client = TestClient(app)
    incoming = "00-" + "d" * 32 + "-" + "e" * 16 + "-01"
    response = client.get("/api/live", headers={"traceparent": incoming})
    assert response.status_code == 200
    assert obs.parse_traceparent(response.headers["traceparent"]) == "d" * 32
    assert obs.parse_traceparent(client.get("/api/live").headers["traceparent"]) not in (None, "d" * 32)
    totals = obs.collect()
    assert totals[("savegeo_http_requests_total", (("method", "GET"), ("route", "/api/live"), ("status_class", "2xx")))] >= 2


def test_metrics_endpoint_requires_an_admin_login():
    from app.main import app

    assert TestClient(app).get("/api/admin/metrics").status_code in (401, 403)
