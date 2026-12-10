"""Quality checks on survey-plot positions (finding T-7).

``assess`` is pure. Errors stop an estimate unless the caller records a justified
exception; warnings are only recorded. Positions are never corrected here.

DESIGN CHOICES, not methodology requirements: the GPS tolerance (default 20 m),
treating positions closer than 1 m as duplicates, and comparing plots as circles of
equal area to flag likely overlap.
"""
from __future__ import annotations

import math

from pyproj import Geod
from shapely.geometry import Point, shape
from shapely.ops import nearest_points
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.dmrv_boundary import BoundaryVersion
from app.db.models.dmrv_field import SurveyPlot, SurveyVisit, TreeMeasurement
from app.services.dmrv.authz import Principal, authorize

DEFAULT_TOLERANCE_M = 20.0
DUPLICATE_M = 1.0
CONFLICT_FLAG = "coordinate_conflict"
_GEOD = Geod(ellps="WGS84")
_ERRORS = frozenset({"outside_boundary", "lat_lon_swapped", "duplicate_coordinates", CONFLICT_FLAG})


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return abs(_GEOD.inv(lon1, lat1, lon2, lat2)[2])


def radius_m(area_m2: float | None) -> float:
    """Radius of a circle with the plot's area; 0 when the area is unknown."""
    return math.sqrt(area_m2 / math.pi) if area_m2 and area_m2 > 0 else 0.0


def conflict_threshold_m(area_m2: float | None) -> float:
    """How far a second position for the same plot may be before it counts as a conflict."""
    return max(DEFAULT_TOLERANCE_M, 2 * radius_m(area_m2))


def _within(polygon, lat: float, lon: float, tolerance_m: float) -> bool:
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return False
    point = Point(lon, lat)
    if polygon.covers(point):
        return True
    edge = nearest_points(polygon, point)[0]
    return distance_m(lat, lon, edge.y, edge.x) <= tolerance_m


def _issue(plot_code: str, code: str, detail: str) -> dict:
    return {"plot_code": plot_code, "code": code, "severity": "error" if code in _ERRORS else "warning", "detail": detail}


def assess(plots: list[dict], boundary_geojson: dict | None, *, tolerance_m: float = DEFAULT_TOLERANCE_M) -> list[dict]:
    """Issues for ``plots`` (dicts with plot_code, latitude, longitude, area_m2, conflict)."""
    polygon = shape(boundary_geojson) if boundary_geojson else None
    issues: list[dict] = []
    located = []
    for plot in plots:
        code, lat, lon = plot["plot_code"], plot["latitude"], plot["longitude"]
        if plot["conflict"]:
            issues.append(_issue(code, CONFLICT_FLAG, "Impor memberi posisi lain untuk plot yang sama."))
        if lat is None or lon is None:
            issues.append(_issue(code, "missing_coordinates", "Plot tidak memiliki koordinat."))
            continue
        if polygon is not None and not _within(polygon, lat, lon, tolerance_m):
            if _within(polygon, lon, lat, tolerance_m):
                issues.append(_issue(code, "lat_lon_swapped", "Posisi masuk batas bila lintang dan bujur ditukar."))
                continue
            issues.append(_issue(code, "outside_boundary", f"Di luar batas proyek lebih dari {tolerance_m:g} m."))
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            located.append(plot)

    found: dict[tuple[str, str], list[str]] = {}
    for index, first in enumerate(located):
        for second in located[index + 1:]:
            gap = distance_m(first["latitude"], first["longitude"], second["latitude"], second["longitude"])
            if gap < DUPLICATE_M:
                kind = "duplicate_coordinates"
            elif gap < radius_m(first["area_m2"]) + radius_m(second["area_m2"]):
                kind = "plots_too_close"
            else:
                continue
            found.setdefault((first["plot_code"], kind), []).append(second["plot_code"])
            found.setdefault((second["plot_code"], kind), []).append(first["plot_code"])
    for (code, kind), others in found.items():
        verb = "Koordinat sama dengan" if kind == "duplicate_coordinates" else "Kemungkinan tumpang tindih dengan"
        issues.append(_issue(code, kind, f"{verb} plot {', '.join(sorted(others))}."))
    return sorted(issues, key=lambda i: (i["plot_code"], i["code"]))


def project_issues(db: Session, project_id: str, boundary: BoundaryVersion | None,
                   *, tolerance_m: float) -> tuple[list[dict], int]:
    """Issues for every plot of the project, so a duplicate of an unused plot is still seen."""
    conflicted: set[str] = set()
    rows = db.execute(
        select(SurveyVisit.plot_id, TreeMeasurement.qa_flags)
        .join(TreeMeasurement, TreeMeasurement.visit_id == SurveyVisit.id)
        .join(SurveyPlot, SurveyPlot.id == SurveyVisit.plot_id)
        .where(SurveyPlot.project_id == project_id)
    )
    for plot_id, flags in rows:
        if CONFLICT_FLAG in (flags or []):
            conflicted.add(plot_id)
    plots = [
        {"plot_code": p.plot_code, "latitude": p.latitude, "longitude": p.longitude, "area_m2": p.area_m2,
         "conflict": p.id in conflicted}
        for p in db.execute(select(SurveyPlot).where(SurveyPlot.project_id == project_id)).scalars()
    ]
    return assess(plots, boundary.validated_geojson if boundary else None, tolerance_m=tolerance_m), len(plots)


def report(db: Session, *, project_id: str, principal: Principal, tolerance_m: float) -> dict:
    authorize(db, project_id, principal, "field.read")
    boundary = db.execute(select(BoundaryVersion).where(BoundaryVersion.project_id == project_id)
                          .order_by(BoundaryVersion.version.desc()).limit(1)).scalar_one_or_none()
    issues, n_plots = project_issues(db, project_id, boundary, tolerance_m=tolerance_m)
    return {
        "boundary_version": boundary.version if boundary else None, "tolerance_m": tolerance_m, "n_plots": n_plots,
        "n_errors": sum(i["severity"] == "error" for i in issues),
        "n_warnings": sum(i["severity"] == "warning" for i in issues),
        "issues": issues,
    }
