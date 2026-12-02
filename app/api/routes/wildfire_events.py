"""Standalone, slug-addressable wildfire read API."""

from __future__ import annotations

import datetime as dt
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from fastapi.responses import FileResponse
from app.core.pagination import PageWindow, page_window, paginate_list, set_page_headers
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.security import get_current_disaster_viewer
import app.api.routes.regions as regions_route
from app.db.models.disaster_event import DisasterEvent
from app.db.models.hotspot import Hotspot
from app.db.models.wildfire_hotspot import WildfireHotspot
from app.db.session import get_db
from app.registries import disaster_model_registry
from app.repositories import disaster_repo
from app.services import (
    cams_archive_service,
    cams_emissions_service,
    disaster_capability_service,
    firms_service,
    wildfire_hotspot_service,
    wildfire_geometry,
    wildfire_region_service,
)

from app.core.viewer_features import require_feature
from app.services.wildfire_catalog import OFFICIAL_REPORTS

router = APIRouter(
    prefix="/disasters/wildfires",
    tags=["wildfires"],
    dependencies=[Depends(require_feature("app.feature.disaster_mapping"))],
)
MAX_MAP_FEATURES = 5000
logger = logging.getLogger(__name__)
ADMIN_REGION_LEVELS = {"province", "city", "district", "village"}


class CamsAggregateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    mode: str = Field(pattern="^(area|grid)$")
    geometry: dict | None = None
    bbox: tuple[float, float, float, float] | None = None

    @model_validator(mode="after")
    def require_bounded_area(self):
        if self.geometry is None and self.bbox is None:
            raise ValueError("geometry or bbox is required")
        if self.bbox is not None:
            west, south, east, north = self.bbox
            if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
                raise ValueError("bbox bounds are invalid")
        if self.geometry is not None and self.geometry.get("type") not in {"Polygon", "MultiPolygon"}:
            raise ValueError("geometry must be a Polygon or MultiPolygon")
        return self
_ADMIN_GEOMETRY_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_ADMIN_GEOMETRY_CACHE_LOCK = threading.RLock()
_ADMIN_GEOMETRY_CACHE_TTL = 86400


def _admin_geometry(level: str, code: str) -> dict:
    key = (level, code)
    with _ADMIN_GEOMETRY_CACHE_LOCK:
        cached = _ADMIN_GEOMETRY_CACHE.get(key)
        if cached and time.time() - cached[0] <= _ADMIN_GEOMETRY_CACHE_TTL:
            return cached[1]
    geometry = wildfire_geometry.province_geometry(code) if level == "province" else None
    if geometry is None:
        geometry = (
            regions_route.get_province_geometry(code)
            if level == "province"
            else regions_route.get_region_geometry(endpoint=level, code=code)
        )
    with _ADMIN_GEOMETRY_CACHE_LOCK:
        _ADMIN_GEOMETRY_CACHE[key] = (time.time(), geometry)
    return geometry


def _filter_by_admin_region(
    event: DisasterEvent,
    features: list[dict],
    region_level: str | None,
    region_code: str | None,
) -> list[dict]:
    if not region_level and not region_code:
        return features
    if region_level not in ADMIN_REGION_LEVELS or not region_code:
        raise HTTPException(status_code=400, detail="region_level dan region_code harus diisi")
    if region_level == "province" and region_code not in (event.province_codes or []):
        raise HTTPException(status_code=400, detail="Provinsi berada di luar cakupan event")
    try:
        return wildfire_region_service.filter_features_by_boundary(
            features, _admin_geometry(region_level, region_code)
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail="Hotspot tidak dapat difilter berdasarkan batas wilayah"
        ) from exc


def _as_region_features(geometry: dict, name: str, code: str, level: str) -> list[dict]:
    if geometry.get("type") == "FeatureCollection":
        features = list(geometry.get("features") or [])
    elif geometry.get("type") == "Feature":
        features = [geometry]
    else:
        features = [{"type": "Feature", "geometry": geometry, "properties": {}}]
    for feature in features:
        properties = feature.get("properties")
        if not isinstance(properties, dict):
            properties = {}
            feature["properties"] = properties
        properties.update({"name": name, "code": code, "level": level})
    return features


def _admin_child_features(event: DisasterEvent, level: str, parent_code: str | None) -> list[dict]:
    if level == "province":
        if parent_code:
            raise HTTPException(status_code=400, detail="Provinsi tidak memiliki wilayah induk")
        codes = event.province_codes or []
        names = event.province or []
        if not codes:
            raise HTTPException(status_code=422, detail="Kode provinsi event belum tersedia")

        def fetch_province(index_code: tuple[int, str]):
            index, code = index_code
            name = names[index] if index < len(names) else code
            return _as_region_features(_admin_geometry("province", code), name, code, level)

        with ThreadPoolExecutor(max_workers=min(5, len(codes))) as executor:
            return [feature for batch in executor.map(fetch_province, enumerate(codes)) for feature in batch]

    if not parent_code:
        raise HTTPException(status_code=400, detail="Pilih wilayah induk terlebih dahulu")
    parent_level = {"city": "province", "district": "city", "village": "district"}.get(level)
    if parent_level is None:
        raise HTTPException(status_code=400, detail="Tingkat wilayah tidak valid")
    if level == "city" and parent_code not in (event.province_codes or []):
        raise HTTPException(status_code=400, detail="Provinsi berada di luar cakupan event")
    result = regions_route.get_region_children_geometries(
        parent_code=parent_code,
        child_endpoint=level,
        parent_endpoint=parent_level,
        limit=10000,
    )
    features = result.get("features", []) if isinstance(result, dict) else []
    if not features:
        raise HTTPException(status_code=502, detail="Batas wilayah turunan tidak tersedia")
    return features


def _map_features(features: list[dict]) -> tuple[list[dict], bool]:
    """Keep map payloads responsive without reducing stored/summary data."""
    if len(features) <= MAX_MAP_FEATURES:
        return features, False
    step = max(1, len(features) // MAX_MAP_FEATURES)
    sampled = features[::step][:MAX_MAP_FEATURES]
    return sampled, True


def _public_status(event: DisasterEvent) -> str:
    return (
        "active"
        if event.status == "published"
        else "archived"
        if event.status == "archived"
        else "monitoring"
    )


def _event(db: Session, slug: str) -> DisasterEvent:
    event = db.execute(
        select(DisasterEvent).where(
            DisasterEvent.slug == slug,
            DisasterEvent.status == "published",
            DisasterEvent.disaster_type == "forest_fire",
        )
    ).scalar_one_or_none()
    if event is None:
        raise HTTPException(status_code=404, detail="Wildfire event not found")
    return event


def _published_burned_area(db: Session, event: DisasterEvent, preloaded: dict | None = None) -> dict | None:
    """Read only a compatible, published burned-area AnalysisResult.

    Hotspot observations and a legacy event field are deliberately not used as
    an area fallback. Missing or stale analysis remains ``None`` instead of
    being presented as a precise-looking estimate.
    """
    model = disaster_model_registry.get_model("fire_burned_area_v1")
    if not model or not model.get("enabled"):
        return None
    if preloaded is not None:
        candidates = [(run, result, inputs) for run, result, inputs in preloaded.get(event.id, [])]
    else:
        candidates = [(run, result, None) for run, result in disaster_repo.list_published_analyses(db, event.id)]
    for run, result, inputs in candidates:
        if run.model_id != "fire_burned_area_v1":
            continue
        capability = disaster_capability_service.validate_persisted_result(db, event, run, result, current_inputs=inputs)
        if not capability.allowed:
            continue
        statistics = result.statistics or {}
        area_ha = statistics.get("area_ha")
        if not isinstance(area_ha, (int, float)) or not math.isfinite(float(area_ha)) or area_ha < 0:
            continue
        published_at = getattr(result, "published_at", None) or getattr(run, "completed_at", None)
        return {
            "area_ha": round(float(area_ha), 2),
            "source": statistics.get("product") or statistics.get("primary_source_id"),
            "dataset_id": statistics.get("dataset_id"),
            "period": statistics.get("period"),
            "coverage": statistics.get("coverage"),
            "unit": statistics.get("unit", "ha"),
            "publication_date": published_at.isoformat() if published_at else None,
            "resolution_m": statistics.get("resolution_m"),
            "area_method": statistics.get("area_method"),
        }
    return None


def _burned_area_summary_fields(area: dict | None) -> dict:
    return {
        "burned_area_ha": area.get("area_ha") if area else None,
        "burned_area_source": area.get("source") if area else None,
    }


def _summary(hotspots: list[Hotspot], event: DisasterEvent) -> dict:
    records = [h.stats or {} for h in hotspots]
    confidence = [
        str(record.get("confidence_category", record.get("confidence_label", "nominal"))).lower()
        for record in records
    ]
    frps = [float(record["frp"]) for record in records if record.get("frp") is not None]
    return {
        "total_hotspots": len(hotspots),
        "high_confidence_hotspots": confidence.count("high"),
        "nominal_confidence_hotspots": confidence.count("nominal"),
        "low_confidence_hotspots": confidence.count("low"),
        "affected_regions": len(event.province_codes or event.province or []),
        "total_frp": sum(frps) if frps else None,
        "average_frp": sum(frps) / len(frps) if frps else None,
        "latest_acquisition_time": max(
            (str(record["acq_datetime_utc"]) for record in records if record.get("acq_datetime_utc")),
            default=event.last_data_at.isoformat() if event.last_data_at else None,
        ),
        "burned_area_ha": getattr(event, "burned_area_ha", None),
        "burned_area_source": None,
        "previous_period_change_pct": None,
    }


def _feature(hotspot: Hotspot) -> dict | None:
    geojson = hotspot.geojson
    if not isinstance(geojson, dict):
        return None
    geometry = geojson.get("geometry", geojson)
    if not isinstance(geometry, dict) or geometry.get("type") != "Point":
        return None
    properties = dict(hotspot.stats or {})
    return {
        "type": "Feature",
        "geometry": geometry,
        "properties": {
            "source": properties.get("source", "curated"),
            "source_label": properties.get("source_label", "Curated hotspot"),
            "latitude": properties.get("latitude"),
            "longitude": properties.get("longitude"),
            "acq_datetime_utc": properties.get("acq_datetime_utc"),
            "acq_date": properties.get("acq_date"),
            "acq_time": properties.get("acq_time", ""),
            "satellite": properties.get("satellite"),
            "instrument": properties.get("instrument"),
            "confidence": properties.get("confidence"),
            "confidence_numeric": properties.get("confidence_numeric"),
            "confidence_label": properties.get(
                "confidence_category", properties.get("confidence_label", "nominal")
            ),
            "frp": properties.get("frp"),
            "bright_ti4": properties.get("bright_ti4"),
            "bright_ti5": properties.get("bright_ti5"),
            "scan": properties.get("scan"),
            "track": properties.get("track"),
            "daynight": properties.get("daynight"),
            "resolution_m": properties.get("resolution_m", 0),
            "is_near_real_time": True,
        },
    }


def _period_dates(event: DisasterEvent, from_date: str | None, to: str | None) -> tuple[str, str]:
    end_date = to or dt.datetime.now(dt.UTC).date().isoformat()
    end = dt.date.fromisoformat(end_date)
    start_date = from_date or (end - dt.timedelta(days=end.weekday())).isoformat()
    return start_date, end_date


def _confidence_categories(confidence: str | None) -> set[str] | None:
    if confidence is None:
        return None
    selected = {item.strip().casefold() for item in confidence.split(",") if item.strip()}
    selected.discard("all")
    return selected


def _stored_wildfire_data(
    db: Session,
    event: DisasterEvent,
    from_date: str | None,
    to: str | None,
    sensor: str | None = None,
    confidence: str | None = None,
    include_features: bool = True,
) -> tuple[list[dict], dict, dict]:
    """Read the persisted cache and refresh its recent observations when stale."""
    refresh_failed = False
    try:
        wildfire_hotspot_service.ensure_initial_sync(db, event)
    except (firms_service.FirmsRequestError, OSError, ValueError) as exc:
        # Keep the public endpoint useful when source data or cached boundaries
        # are temporarily unavailable; persisted observations remain readable.
        logger.warning("Unable to refresh FIRMS cache for wildfire scope %s: %s", event.slug, exc)
        refresh_failed = True

    start_date, end_date = _period_dates(event, from_date, to)
    normalized_sensor = None if not sensor or sensor.casefold() == "all" else sensor
    features = (
        wildfire_hotspot_service.list_event_features(
            db,
            event.id,
            start_date,
            end_date,
            sensor=normalized_sensor,
            confidence_categories=_confidence_categories(confidence),
        )
        if include_features
        else []
    )
    # A populated cache can validly return no rows for a sensor/confidence
    # filter, so don't fall back to legacy curated rows in that case.
    has_persisted_rows = wildfire_hotspot_service.has_event_rows(db, event.id)

    if has_persisted_rows:
        summary = (
            wildfire_hotspot_service.summarize(features)
            if include_features
            else wildfire_hotspot_service.summarize_event(
                db,
                event.id,
                start_date,
                end_date,
                sensor=normalized_sensor,
                confidence_categories=_confidence_categories(confidence),
            )
        )
        burned_area = _published_burned_area(db, event)
        summary.update(
            {
                "affected_regions": len(event.province_codes or event.province or []),
                **_burned_area_summary_fields(burned_area),
                "previous_period_change_pct": None,
            }
        )
        synced_at = event.hotspot_last_synced_at or event.last_synced_at
        metadata = {
            "source": "NASA FIRMS",
            "storage": "database",
            "fetched_at": synced_at.isoformat() if synced_at else None,
            "last_synced_at": synced_at.isoformat() if synced_at else None,
            "stale": refresh_failed or wildfire_hotspot_service.hotspot_cache_is_stale(event),
            "attribution": "Data: NASA FIRMS / NASA EOSDIS LANCE",
            "disclaimer": "Hotspot adalah indikasi anomali termal dan bukan bukti tunggal area terbakar.",
        }
        return features, summary, metadata

    # Backward-compatible fallback for legacy admin-curated rows created before
    # the persisted NASA observation table was introduced.
    hotspots = list(
        db.execute(
            select(Hotspot).where(Hotspot.event_id == event.id, Hotspot.is_published.is_(True))
        ).scalars()
    )
    burned_area = _published_burned_area(db, event)
    summary = _summary(hotspots, event)
    summary.update(_burned_area_summary_fields(burned_area))
    legacy_features = [feature for hotspot in hotspots if (feature := _feature(hotspot))]
    return (
        legacy_features if include_features else [],
        summary,
        {
            "source": "curated",
            "storage": "database",
            "fetched_at": dt.datetime.now(dt.UTC).isoformat(),
            "last_synced_at": None,
            "stale": False,
            "attribution": event.source or "SaveGeo",
            "disclaimer": "Hotspot adalah indikasi anomali termal dan bukan bukti tunggal area terbakar.",
        },
    )


def _hotspot_counts(db: Session, event_ids: list[int]) -> dict[int, tuple[int, int]]:
    """Published hotspot and high-confidence counts for a page of events, in two queries."""
    if not event_ids:
        return {}
    confidence = func.lower(func.coalesce(
        WildfireHotspot.stats["confidence_category"].as_string(),
        WildfireHotspot.stats["confidence_label"].as_string(),
    ))
    counts = {
        event_id: (int(total), int(high))
        for event_id, total, high in db.execute(
            select(WildfireHotspot.event_id, func.count(), func.count().filter(confidence == "high"))
            .where(WildfireHotspot.event_id.in_(event_ids), WildfireHotspot.is_published.is_(True))
            .group_by(WildfireHotspot.event_id)
        )
    }
    missing = [event_id for event_id in event_ids if counts.get(event_id, (0, 0))[0] == 0]
    if missing:
        for event_id, total in db.execute(
            select(Hotspot.event_id, func.count()).where(Hotspot.event_id.in_(missing), Hotspot.is_published.is_(True))
            .group_by(Hotspot.event_id)
        ):
            counts[event_id] = (int(total), counts.get(event_id, (0, 0))[1])
    return counts


@router.get("/events")
def list_wildfire_events(
    response: Response,
    window: PageWindow = Depends(page_window),
    search: str | None = None,
    year: int | None = None,
    status: str | None = None,
    province: str | None = None,
    severity: str | None = None,
    sort: str = "latest",
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    stmt = select(DisasterEvent).where(
        DisasterEvent.status == "published",
        DisasterEvent.disaster_type == "forest_fire",
        or_(DisasterEvent.slug.is_(None), DisasterEvent.slug != "all"),
    )
    if year:
        stmt = stmt.where(DisasterEvent.year == year)
    if severity:
        stmt = stmt.where(DisasterEvent.severity == severity)
    if search:
        stmt = stmt.where(func.lower(DisasterEvent.name).contains(search.lower(), autoescape=True))
    if sort != "hotspots" and not province:
        # Page in SQL: one count and one window, so a request reads at most one page
        # of events however many are stored (finding C-7).
        total_events = int(db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0)
        events = list(db.execute(
            stmt.order_by(DisasterEvent.updated_at.desc(), DisasterEvent.id.desc())
            .offset(window.offset).limit(window.limit)
        ).scalars())
        set_page_headers(response, total_events, window, len(events))
    else:
        # ``province`` is a JSON list and "hotspots" ordering needs every count, so
        # these two shapes still read the filtered set before slicing.
        events = list(db.execute(stmt).scalars())
        if province:
            events = [event for event in events if province in (event.province or [])]
        total_events = len(events)
        if sort != "hotspots":
            events = sorted(events, key=lambda event: str(event.updated_at), reverse=True)
            events = paginate_list(events, window, response)
    for event in events:
        # Keep the catalog endpoint quick; a public detail request refreshes
        # stale observations for its selected region.
        if event.hotspot_last_synced_at is None:
            try:
                wildfire_hotspot_service.ensure_initial_sync(db, event)
            except firms_service.FirmsRequestError:
                # The persisted cache remains readable when NASA FIRMS is
                # temporarily unavailable.
                pass
    hotspot_counts = _hotspot_counts(db, [event.id for event in events])
    model = disaster_model_registry.get_model("fire_burned_area_v1")
    burned_area_inputs = (disaster_repo.list_published_analyses_batch(db, [event.id for event in events], "fire_burned_area_v1")
                          if model and model.get("enabled") else {})
    items = []
    for event in events:
        count, high_confidence_count = hotspot_counts.get(event.id, (0, 0))
        data = event.to_dict()
        data["official_reports"] = OFFICIAL_REPORTS.get(event.slug or "", [])
        burned_area = _published_burned_area(db, event, burned_area_inputs)
        data.update(
            {
                "title": data["name"],
                "provinces": data.get("province", []),
                "status": _public_status(event),
                "hotspot_count": count,
                "high_confidence_count": high_confidence_count,
                **_burned_area_summary_fields(burned_area),
            }
        )
        items.append(data)
    if sort == "hotspots":
        items.sort(key=lambda item: item["hotspot_count"], reverse=True)
        items = paginate_list(items, window, response)
    else:
        items.sort(key=lambda item: str(item.get("updated_at")), reverse=True)
    return {
        "events": items,
        "updated_at": max(
            (str(item["updated_at"]) for item in items if item.get("updated_at")), default=None
        ),
        "total": total_events,
    }


@router.get("/events/{slug}")
def get_wildfire_event(slug: str, viewer=Depends(get_current_disaster_viewer), db: Session = Depends(get_db)):
    event = _event(db, slug)
    data = event.to_dict()
    data["official_reports"] = OFFICIAL_REPORTS.get(event.slug or "", [])
    burned_area = _published_burned_area(db, event)
    data["status"] = _public_status(event)
    data["title"] = data["name"]
    data["provinces"] = ["Seluruh Indonesia"] if event.slug == "all" else data.get("province", [])
    data.update(_burned_area_summary_fields(burned_area))
    return {"event": data}


@router.get("/events/{slug}/summary")
def get_wildfire_summary(
    slug: str,
    from_date: str | None = Query(None, alias="from"),
    to: str | None = None,
    confidence: str | None = None,
    region_level: str | None = None,
    region_code: str | None = None,
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    event = _event(db, slug)
    features, summary, _ = _stored_wildfire_data(db, event, from_date, to, confidence=confidence)
    if region_level or region_code:
        features = _filter_by_admin_region(event, features, region_level, region_code)
        summary = wildfire_hotspot_service.summarize(features)
        summary.update({"affected_regions": 1, "burned_area_ha": None, "burned_area_source": None})
    return summary


@router.get("/events/{slug}/hotspots")
def get_wildfire_hotspots(
    slug: str,
    from_date: str | None = Query(None, alias="from"),
    to: str | None = None,
    sensor: str | None = None,
    confidence: str | None = None,
    region_level: str | None = None,
    region_code: str | None = None,
    include_features: bool = Query(True),
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    event = _event(db, slug)
    needs_region_filter = bool(region_level or region_code)
    features, summary, metadata = _stored_wildfire_data(
        db,
        event,
        from_date,
        to,
        sensor,
        confidence,
        include_features=include_features or needs_region_filter,
    )
    if region_level or region_code:
        features = _filter_by_admin_region(event, features, region_level, region_code)
        summary = wildfire_hotspot_service.summarize(features)
        summary.update({"affected_regions": 1, "burned_area_ha": None, "burned_area_source": None})
        metadata = {**metadata, "region_level": region_level, "region_code": region_code}
    map_features, truncated = _map_features(features) if include_features else ([], False)
    metadata = {
        **metadata,
        "total_features": int(summary.get("total_hotspots", len(features))),
        "returned_features": len(map_features),
        "truncated_for_map": truncated,
        "features_included": include_features,
    }
    return {
        "features": map_features,
        "summary": summary,
        "timeline": summary.get("by_day", []),
        "metadata": metadata,
    }


@router.get("/events/{slug}/region-statistics")
def get_wildfire_region_statistics(
    slug: str,
    level: str = Query(..., pattern="^(province|city|district|village)$"),
    parent_code: str | None = None,
    from_date: str | None = Query(None, alias="from"),
    to: str | None = None,
    sensor: str | None = None,
    confidence: str | None = None,
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    event = _event(db, slug)
    features, _, _ = _stored_wildfire_data(db, event, from_date, to, sensor, confidence)
    try:
        regions = _admin_child_features(event, level, parent_code)
        statistics = wildfire_region_service.summarize_by_region(features, regions)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail="Statistik hotspot per wilayah tidak dapat dimuat"
        ) from exc
    return {
        "level": level,
        "parent_code": parent_code,
        "total_hotspots": len(features),
        "regions": statistics,
        "attribution": "NASA FIRMS / NASA EOSDIS LANCE; batas administratif Indonesia",
    }


@router.get("/events/{slug}/timeline")
def get_wildfire_timeline(
    slug: str,
    from_date: str | None = Query(None, alias="from"),
    to: str | None = None,
    sensor: str | None = None,
    confidence: str | None = None,
    region_level: str | None = None,
    region_code: str | None = None,
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    event = _event(db, slug)
    features, summary, _ = _stored_wildfire_data(db, event, from_date, to, sensor, confidence)
    if region_level or region_code:
        features = _filter_by_admin_region(event, features, region_level, region_code)
        summary = wildfire_hotspot_service.summarize(features)
    return {"timeline": summary.get("by_day", [])}


@router.get("/events/{slug}/regions")
def get_wildfire_regions(
    slug: str, viewer=Depends(get_current_disaster_viewer), db: Session = Depends(get_db)
):
    event = _event(db, slug)
    return {
        "provinces": [
            {"code": code, "name": name, "hotspot_count": None}
            for code, name in zip(event.province_codes or [], event.province or [])
        ],
        "cities": [],
    }


@router.get("/events/{slug}/burned-area")
def get_wildfire_burned_area(
    slug: str, viewer=Depends(get_current_disaster_viewer), db: Session = Depends(get_db)
):
    event = _event(db, slug)
    area = _published_burned_area(db, event)
    if area:
        return {
            "available": True,
            **area,
            "note": "Luas hasil produk burned-area terpublikasi; bukan jumlah hotspot.",
        }
    return {
        "available": False,
        "area_ha": None,
        "source": None,
        "period": None,
        "publication_date": None,
        "coverage": None,
        "unit": "ha",
        "note": "Tidak ada produk luas terbakar yang terpasang untuk event ini.",
    }


@router.get("/events/{slug}/emissions/capabilities")
def get_wildfire_emissions_capabilities(
    slug: str,
    response: Response,
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    # Resolve the published event before exposing product status, matching the
    # existing wildfire API's publication and feature-permission boundary.
    _event(db, slug)
    response.headers["Cache-Control"] = "private, no-store"
    return cams_archive_service.capabilities(slug)


@router.get("/events/{slug}/emissions/summary")
def get_wildfire_emissions_summary(
    slug: str,
    response: Response,
    product: str = Query(...),
    version: str = Query(...),
    variable: str = Query(...),
    valid_at: str = Query(...),
    region_code: str | None = None,
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    _event(db, slug)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        request = cams_emissions_service.validate_request(product, version, variable, valid_at)
    except cams_emissions_service.CamsRequestError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from None
    capabilities = cams_archive_service.capabilities(slug)
    if capabilities.get("data_available"):
        try:
            return cams_archive_service.request_summary(slug, request, region_code)
        except cams_emissions_service.CamsRequestError as exc:
            raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc)}) from None
    raise HTTPException(
        status_code=503,
        headers={"Cache-Control": "private, no-store"},
        detail={
            "code": capabilities["blocked_reason"],
            "message": "Data CAMS belum tersedia untuk ditampilkan. Tidak ada nilai emisi nol yang diasumsikan.",
            "request": request,
        },
    )


@router.get("/events/{slug}/emissions/archive")
def get_wildfire_emissions_archive(
    slug: str,
    response: Response,
    scope: str = Query("event", pattern="^(event|world)$"),
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    _event(db, slug)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return cams_archive_service.public_archive("world" if scope == "world" else slug)
    except cams_emissions_service.CamsRequestError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc)}) from None


@router.post("/events/{slug}/emissions/aggregate/{layer_id}/{frame_id}")
def aggregate_wildfire_emissions(
    slug: str,
    layer_id: str,
    frame_id: str,
    payload: CamsAggregateRequest,
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    _event(db, slug)
    try:
        return cams_archive_service.aggregate(
            slug,
            layer_id,
            frame_id,
            payload.mode,
            geometry=payload.geometry,
            bbox=payload.bbox,
        )
    except cams_emissions_service.CamsRequestError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc)}) from None


@router.get("/events/{slug}/emissions/point/{layer_id}/{frame_id}")
def get_wildfire_emissions_point(
    slug: str,
    layer_id: str,
    frame_id: str,
    response: Response,
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    scope: str = Query("event", pattern="^(event|world)$"),
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    _event(db, slug)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return cams_archive_service.point("world" if scope == "world" else slug, layer_id, frame_id, lat, lon)
    except cams_emissions_service.CamsRequestError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc)}) from None


@router.get("/events/{slug}/emissions/tiles/{layer_id}/{frame_id}/{z}/{x}/{y}.png")
def get_wildfire_emissions_tile(
    slug: str,
    layer_id: str,
    frame_id: str,
    z: int,
    x: int,
    y: int,
    scope: str = Query("event", pattern="^(event|world)$"),
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    _event(db, slug)
    try:
        content = cams_archive_service.tile("world" if scope == "world" else slug, layer_id, frame_id, z, x, y)
    except cams_emissions_service.CamsRequestError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc)}) from None
    return Response(
        content=content, media_type="image/png", headers={"Cache-Control": "private, max-age=300"}
    )


@router.get("/events/{slug}/emissions/download/{layer_id}/{frame_id}.tif")
def download_wildfire_emissions_field(
    slug: str,
    layer_id: str,
    frame_id: str,
    viewer=Depends(get_current_disaster_viewer),
    db: Session = Depends(get_db),
):
    _event(db, slug)
    try:
        _, frame, path = cams_archive_service.resolve_frame(slug, layer_id, frame_id)
    except cams_emissions_service.CamsRequestError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc)}) from None
    name = f"{slug}_{layer_id}_{frame['valid_at'][:10]}_{frame_id}.tif"
    return FileResponse(
        path, media_type="image/tiff", filename=name, headers={"Cache-Control": "private, no-store"}
    )
