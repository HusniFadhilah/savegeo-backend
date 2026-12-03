from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]


def test_production_observability_is_internal_bounded_and_configured():
    compose = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    api_image = services["api"]["image"]
    for service_name in ("api", "dmrv-worker", "analysis-worker", "field-prediction-worker", "green-ranking-worker"):
        assert services[service_name]["environment"]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://jaeger:4318"

    exporter = services["metrics-exporter"]
    assert exporter["image"] == api_image
    assert exporter["read_only"] is True
    assert exporter["volumes"] == ["./var/metrics:/app/var/metrics:ro"]
    assert "ports" not in exporter

    jaeger = services["jaeger"]
    assert jaeger["ports"] == ["127.0.0.1:11686:16686"]
    jaeger_config = yaml.safe_load((ROOT / "deploy/observability/jaeger.yaml").read_text(encoding="utf-8"))
    assert jaeger_config["receivers"]["otlp"]["protocols"]["http"]["endpoint"] == "0.0.0.0:4318"
    badger = jaeger_config["extensions"]["jaeger_storage"]["backends"]["savegeo"]["badger"]
    assert badger["ephemeral"] is False
    assert badger["ttl"]["spans"] == "168h"

    prometheus = services["prometheus"]
    assert prometheus["ports"] == ["127.0.0.1:19090:9090"]
    assert "--storage.tsdb.retention.time=15d" in prometheus["command"]
    assert "--storage.tsdb.retention.size=2GB" in prometheus["command"]
    prometheus_config = yaml.safe_load((ROOT / "deploy/observability/prometheus.yml").read_text(encoding="utf-8"))
    targets = {
        job["job_name"]: job["static_configs"][0]["targets"]
        for job in prometheus_config["scrape_configs"]
    }
    assert targets == {
        "savegeo-app": ["metrics-exporter:9108"],
        "savegeo-traces": ["jaeger:8888"],
    }
