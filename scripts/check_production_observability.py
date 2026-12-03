"""Prove a fresh production health request reaches Prometheus and Jaeger."""
from __future__ import annotations

import json
import re
import time
from email.message import Message
import urllib.error
import urllib.parse
import urllib.request

API_READY_URL = "http://127.0.0.1:8086/api/ready"
PROMETHEUS_URL = "http://127.0.0.1:19090"
JAEGER_URL = "http://127.0.0.1:11686"
_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$")


class ObservabilityCheckError(RuntimeError):
    """Raised when a live trace or metric is not visible after the deployment."""


def _get(url: str, timeout: float = 3.0) -> tuple[bytes, Message]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed loopback targets
        body = response.read(1_048_577)
        if len(body) > 1_048_576:
            raise ObservabilityCheckError("Telemetry endpoint returned an oversized response")
        return body, response.headers


def _prometheus_query(base_url: str, query: str) -> list[dict[str, object]]:
    url = f"{base_url.rstrip('/')}/api/v1/query?{urllib.parse.urlencode({'query': query})}"
    body, _headers = _get(url)
    payload = json.loads(body)
    if payload.get("status") != "success":
        raise ObservabilityCheckError("Prometheus query failed")
    result = payload.get("data", {}).get("result", [])
    return result if isinstance(result, list) else []


def _is_up(result: list[dict[str, object]]) -> bool:
    return bool(result) and all(
        isinstance(row.get("value"), list)
        and len(row["value"]) >= 2
        and float(row["value"][1]) == 1.0
        for row in result
    )


def _has_positive_sample(result: list[dict[str, object]]) -> bool:
    return any(
        isinstance(row.get("value"), list)
        and len(row["value"]) >= 2
        and float(row["value"][1]) > 0.0
        for row in result
    )


def _contains_trace(body: bytes, trace_id: str) -> bool:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    # Jaeger 2.23's stable HTTP API wraps the OTLP response in {"result": ...}.
    result = payload.get("result")
    if isinstance(result, dict):
        payload = result
    resource_spans = payload.get("resourceSpans")
    if not isinstance(resource_spans, list):
        return False
    for resource in resource_spans:
        if not isinstance(resource, dict):
            continue
        scope_spans = resource.get("scopeSpans")
        if not isinstance(scope_spans, list):
            continue
        for scope in scope_spans:
            if not isinstance(scope, dict):
                continue
            spans = scope.get("spans")
            if not isinstance(spans, list):
                continue
            if any(
                isinstance(span, dict)
                and str(span.get("traceId", "")).lower() == trace_id.lower()
                for span in spans
            ):
                return True
    return False


def verify_production_observability(
    *,
    api_url: str = API_READY_URL,
    prometheus_url: str = PROMETHEUS_URL,
    jaeger_url: str = JAEGER_URL,
    timeout_seconds: float = 90.0,
    poll_interval: float = 3.0,
) -> None:
    """Send one fresh request and wait until its metric and trace are queryable."""
    _body, headers = _get(api_url)
    traceparent = headers.get("traceparent", "")
    match = _TRACEPARENT.fullmatch(traceparent)
    if not match:
        raise ObservabilityCheckError("API readiness response did not include a valid trace context")
    trace_id = match.group(1)
    metric_query = 'sum(increase(savegeo_http_requests_total{route="/api/ready"}[2m]))'
    deadline = time.monotonic() + timeout_seconds

    while time.monotonic() < deadline:
        try:
            metrics_up = _is_up(_prometheus_query(prometheus_url, 'up{job="savegeo-app"}'))
            recent_request = _has_positive_sample(_prometheus_query(prometheus_url, metric_query))
            trace_url = f"{jaeger_url.rstrip('/')}/api/v3/traces/{trace_id}"
            trace_body, _trace_headers = _get(trace_url)
            trace_visible = _contains_trace(trace_body, trace_id)
            if metrics_up and recent_request and trace_visible:
                return
        except (OSError, ValueError, KeyError, TypeError, ObservabilityCheckError, urllib.error.URLError):
            pass
        time.sleep(max(0.1, poll_interval))

    raise ObservabilityCheckError(
        "A fresh API request did not become visible in both Prometheus and Jaeger before timeout"
    )


def main() -> None:
    verify_production_observability()
    print("Production metrics scrape and fresh trace: PASS")


if __name__ == "__main__":
    main()
