"""One call that wires logging, outbound counters, and optional trace export (finding C-10)."""
from __future__ import annotations

from app.core import observability, outbound_telemetry, tracing


def bootstrap(service_name: str) -> dict[str, bool]:
    """Idempotent per process; the API and every worker call it before serving work."""
    observability.configure_logging()
    return {
        "outbound_instrumented": outbound_telemetry.install(),
        "tracing_enabled": tracing.configure(service_name),
    }
