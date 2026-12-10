"""Audit ratchet for list endpoints (finding C-7).

Every GET collection endpoint (no path parameter) must either accept a paging
parameter or be classified here. ``STATIC_OR_BOUNDED`` endpoints return catalogs,
status documents, or per-user lists that are capped in code, so their size does
not grow with stored data. ``VOLUME_PRONE`` endpoints can grow with data and
still lack paging: they are the remaining C-7 debt and must shrink over time,
never grow. A new unpaginated collection endpoint fails this test until it is
paginated or consciously classified.
"""

from __future__ import annotations

from app.main import app

PAGING_PARAMS = {"limit", "page", "offset", "page_size", "per_page", "length", "start", "cursor"}

# Endpoints whose size grows with stored data. Empty on purpose: every such list
# is paginated (``limit``/``offset``, see app/core/pagination.py). Keep it empty;
# a new unpaginated collection endpoint must be paginated or classified below.
VOLUME_PRONE: set[str] = set()

STATIC_OR_BOUNDED = {
    "/api/admin/metrics",  # one Prometheus document with a bounded label set
    "/api/admin/providers/health",  # one fixed entry per data provider (six)
    "/api/admin/auth/mfa/events",  # newest 20 audit rows of the signed-in admin only
    "/api/admin/satellite-providers",  # static provider registry plus overrides
    "/api/admin/imagery-providers",  # static imagery provider catalog
    "/api/admin/landcover-models",  # fixed land-cover model keys
    "/api/carbon/green-rankings/history",  # top ten per period and cohort
    "/api/map-layers",  # static map layer registry
    "/api/landcover/datasets",  # fixed land-cover dataset options
    "/",
    "/api/live",
    "/api/ready",
    "/api/health",
    "/api/version",
    "/api/dmrv/examples/arr-accounting",
    "/api/dmrv/dashboard",
    "/api/dmrv/allometry-library",  # fixed built-in equation list
    "/api/app/features",
    "/api/basemaps",
    "/api/maps/apple-mapkit/status",
    "/api/maps/apple-mapkit/token",
    "/api/vegetation/catalog",
    "/api/vegetation/satellites",
    "/api/vegetation/cloud-mask-techniques",
    "/api/regions/provinces",
    "/api/regions/provinces/geometries",
    "/api/regions/cities",
    "/api/regions/districts",
    "/api/regions/villages",
    "/api/regions/geometry",
    "/api/regions/islands",
    "/api/regions/indonesia/geometry",
    "/api/regions/global/countries",
    "/api/companies/provinces",
    "/api/chat/sessions",  # capped by MAX_SESSIONS_RETURNED
    "/api/utils/geocode",
    "/api/utils/imagery-date",
    "/api/admin/auth/me",
    "/api/admin/gee/status",
    "/api/admin/arcgis/status",
    "/api/admin/config/public",
    "/api/admin/config",
    "/api/admin/roles/viewer-features",
    "/api/admin/companies/provinces",
    "/api/admin/key-pool/status",
    "/api/admin/openrouter/models",
    "/api/admin/ollama/models",
    "/api/admin/ai/health",
    "/api/carbon/segmentation/models",
    "/api/carbon/extensions/catalog",
    "/api/carbon/extensions/productivity-years",
    "/api/carbon/extensions/blue-carbon/catalog",
    "/api/carbon/datasets/health",
    "/api/carbon/tiles/metrics",
    "/api/admin/carbon-calibration/field-template",
    "/api/admin/carbon-calibration/field-methods",
    "/api/carbon/chloris/status",
    "/api/disaster/firms/sources",
    "/api/disaster/firms/wms",
    "/api/disaster/wind",
    "/api/disaster/sources",
    "/api/disasters/segmentation/status",
    "/api/admin/disasters/models",
    "/api/auth/config",
    "/api/auth/me",
    "/api/geoid/egm2008/status",
    "/api/agent/capabilities",
    "/api/agent/providers",
    "/api/crop-monitoring/commodities",
    "/api/crop-monitoring/weather-providers",
    "/api/imagery/samgeo/status",
    "/api/imagery/providers",
    "/api/imagery/provider-status",
    "/api/imagery/nasa-gibs/layers",
    "/api/imagery/advanced/capabilities",
    "/api/imagery/stac-source",
    "/api/imagery/commercial-source",
}


def _unpaginated_collection_paths() -> set[str]:
    found = set()
    for path, operations in app.openapi()["paths"].items():
        operation = operations.get("get")
        if operation is None or "{" in path:
            continue
        if not {parameter["name"] for parameter in operation.get("parameters", [])} & PAGING_PARAMS:
            found.add(path)
    return found


def test_every_unpaginated_collection_endpoint_is_classified():
    unclassified = _unpaginated_collection_paths() - VOLUME_PRONE - STATIC_OR_BOUNDED
    assert unclassified == set(), (
        "paginate these list endpoints or classify them in tests/test_list_endpoint_pagination_audit.py: "
        f"{sorted(unclassified)}"
    )


def test_volume_prone_debt_only_contains_endpoints_that_still_lack_paging():
    # When a listed endpoint gains a paging parameter, remove it from VOLUME_PRONE.
    stale = VOLUME_PRONE - _unpaginated_collection_paths()
    assert stale == set(), f"already paginated, remove from VOLUME_PRONE: {sorted(stale)}"


PAGINATED = {
    "/api/organizations", "/api/dmrv/projects", "/api/admin/users", "/api/admin/gee/credentials",
    "/api/admin/models", "/api/admin/roles", "/api/admin/carbon-calibration/datasets",
    "/api/carbon/calibration-models", "/api/disasters", "/api/disasters/wildfires/events",
    "/api/datasets", "/api/carbon/datasets",
}


def test_growing_lists_expose_bounded_limit_and_offset():
    paths = app.openapi()["paths"]
    for path in sorted(PAGINATED):
        parameters = {p["name"]: p for p in paths[path]["get"]["parameters"]}
        assert {"limit", "offset"} <= set(parameters), path
        limit = parameters["limit"]["schema"]
        assert limit["maximum"] == 1000 and limit["default"] == 500, path
        assert parameters["offset"]["schema"]["minimum"] == 0, path
