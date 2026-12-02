"""Read/write helpers shared by both `admin_disaster.py` and `disaster.py`
(user) routers, so the two route modules never duplicate query logic that
has to agree on the publish boundary. The one rule every read helper here
respects: **User-facing queries always filter `is_published`/`status`
themselves** - callers on the user side must pass `published_only=True`.

Written first (ahead of the route modules) precisely so route implementation
work can proceed in parallel against a single, already-correct data-access
layer instead of two routers each growing their own queries.
"""
from __future__ import annotations

import datetime as dt
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models.analysis_result import AnalysisResult
from app.db.models.analysis_run import AnalysisRun
from app.db.models.disaster_aoi import DisasterAOI
from app.db.models.disaster_event import DisasterEvent
from app.db.models.hotspot import Hotspot
from app.db.models.satellite_imagery import SatelliteImagery

# --- Disaster events ---------------------------------------------------


def _event_slug(name: str) -> str:
    return re.sub(r"^-|-$", "", re.sub(r"[^a-z0-9]+", "-", name.lower()))


def create_event(db: Session, data: dict, created_by: int | None) -> DisasterEvent:
    event_date = data.get("event_date")
    slug = data.get("slug") or _event_slug(data["name"])
    existing = db.execute(select(DisasterEvent).where(DisasterEvent.slug == slug).limit(1)).scalars().first()
    if existing is not None:
        return existing
    event = DisasterEvent(
        name=data["name"],
        disaster_type=data["disaster_type"],
        location_name=data.get("location_name"),
        province=data.get("province") or [],
        district=data.get("district") or [],
        event_date=data.get("event_date"),
        start_date=data.get("start_date"),
        end_date=data.get("end_date"),
        status=data.get("status", "draft"),
        severity=data.get("severity"),
        description=data.get("description"),
        source=data.get("source"),
        thumbnail=data.get("thumbnail"),
        slug=slug,
        short_title=data.get("short_title") or data["name"],
        monitoring_from=data.get("monitoring_from") or data.get("start_date"),
        monitoring_to=data.get("monitoring_to") or data.get("end_date"),
        year=data.get("year") or (getattr(event_date, "year", None) if event_date else None),
        country_code=data.get("country_code") or "ID",
        province_codes=data.get("province_codes") or [],
        city_codes=data.get("city_codes") or [],
        bbox=data.get("bbox"),
        center_lat=data.get("center_lat"),
        center_lon=data.get("center_lon"),
        default_zoom=data.get("default_zoom"),
        source_ids=data.get("source_ids") or [],
        hotspot_dataset_ids=data.get("hotspot_dataset_ids") or [],
        burned_area_dataset_ids=data.get("burned_area_dataset_ids") or [],
        boundary_source=data.get("boundary_source"),
        methodology=data.get("methodology"),
        limitations=data.get("limitations") or [],
        is_featured=bool(data.get("is_featured", False)),
        is_public=bool(data.get("is_public", data.get("status") == "published")),
        created_by=created_by,
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return event


def update_event(db: Session, event: DisasterEvent, data: dict) -> DisasterEvent:
    for field in (
        "name", "disaster_type", "location_name", "province", "district",
        "event_date", "start_date", "end_date", "status", "severity",
        "description", "source", "thumbnail", "slug", "short_title", "monitoring_from", "monitoring_to",
        "year", "country_code", "province_codes", "city_codes", "bbox", "center_lat", "center_lon",
        "default_zoom", "source_ids", "hotspot_dataset_ids", "burned_area_dataset_ids", "boundary_source",
        "methodology", "limitations", "is_featured", "is_public", "updated_by",
    ):
        if field in data:
            setattr(event, field, data[field])
    if event.status == "published" and event.published_at is None:
        event.published_at = dt.datetime.now(dt.UTC)
    event.is_public = event.status == "published"
    db.commit()
    db.refresh(event)
    return event


def get_event(db: Session, event_id: int) -> DisasterEvent | None:
    return db.get(DisasterEvent, event_id)


def delete_event(db: Session, event: DisasterEvent) -> None:
    db.delete(event)
    db.commit()


def _events_query(
    *,
    published_only: bool,
    status: str | None = None,
    disaster_type: str | None = None,
    severity: str | None = None,
    year: int | None = None,
    search: str | None = None,
):
    stmt = select(DisasterEvent)
    if published_only:
        stmt = stmt.where(DisasterEvent.status == "published", DisasterEvent.is_public.is_(True))
    elif status:
        stmt = stmt.where(DisasterEvent.status == status)
    if disaster_type:
        stmt = stmt.where(DisasterEvent.disaster_type == disaster_type)
    if severity:
        stmt = stmt.where(DisasterEvent.severity == severity)
    if year:
        stmt = stmt.where(
            (DisasterEvent.event_date >= dt.date(year, 1, 1))
            & (DisasterEvent.event_date <= dt.date(year, 12, 31))
        )
    if search:
        like = f"%{search}%"
        stmt = stmt.where(DisasterEvent.name.ilike(like))
    return stmt


def list_events(
    db: Session,
    *,
    published_only: bool,
    status: str | None = None,
    disaster_type: str | None = None,
    province: str | None = None,
    severity: str | None = None,
    year: int | None = None,
    search: str | None = None,
) -> list[DisasterEvent]:
    stmt = _events_query(
        published_only=published_only, status=status, disaster_type=disaster_type,
        severity=severity, year=year, search=search,
    ).order_by(DisasterEvent.event_date.desc().nullslast(), DisasterEvent.created_at.desc())
    events = list(db.execute(stmt).scalars().all())
    if province:
        events = [e for e in events if province in (e.province or [])]
    return events


def list_events_window(
    db: Session,
    *,
    limit: int,
    offset: int,
    published_only: bool,
    status: str | None = None,
    disaster_type: str | None = None,
    province: str | None = None,
    severity: str | None = None,
    year: int | None = None,
    search: str | None = None,
) -> tuple[list[DisasterEvent], int]:
    """One ordered window of events plus the filtered total, paged in SQL (finding C-7).

    ``province`` is a JSON list column, so that filter alone keeps the in-memory path.
    """
    if province:
        events = list_events(
            db, published_only=published_only, status=status, disaster_type=disaster_type,
            province=province, severity=severity, year=year, search=search,
        )
        return events[offset: offset + limit], len(events)
    stmt = _events_query(
        published_only=published_only, status=status, disaster_type=disaster_type,
        severity=severity, year=year, search=search,
    )
    total = int(db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0)
    rows = db.execute(
        stmt.order_by(DisasterEvent.event_date.desc().nullslast(), DisasterEvent.created_at.desc(), DisasterEvent.id.desc())
        .offset(offset).limit(limit)
    ).scalars().all()
    return list(rows), total


def list_events_page(
    db: Session,
    *,
    page: int,
    page_size: int,
    published_only: bool,
    status: str | None = None,
    disaster_type: str | None = None,
    severity: str | None = None,
    year: int | None = None,
    search: str | None = None,
) -> tuple[list[DisasterEvent], int]:
    """Return a stable, bounded event page and its filtered total."""
    stmt = _events_query(
        published_only=published_only, status=status, disaster_type=disaster_type,
        severity=severity, year=year, search=search,
    )
    total = int(db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0)
    rows = db.execute(
        stmt.order_by(DisasterEvent.event_date.desc().nullslast(), DisasterEvent.created_at.desc(), DisasterEvent.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).scalars().all()
    return list(rows), total


def event_has_published_result(db: Session, event_id: int) -> bool:
    stmt = (
        select(AnalysisResult.id)
        .join(AnalysisRun, AnalysisRun.id == AnalysisResult.run_id)
        .where(AnalysisRun.event_id == event_id, AnalysisResult.is_published.is_(True))
        .limit(1)
    )
    return db.execute(stmt).first() is not None


# --- AOI -----------------------------------------------------------------


def create_aoi(db: Session, event_id: int, data: dict) -> DisasterAOI:
    aoi = DisasterAOI(
        event_id=event_id,
        geojson=data["geojson"],
        area_ha=data.get("area_ha"),
        centroid=data.get("centroid"),
        bbox=data.get("bbox"),
        source=data.get("source", "draw"),
    )
    db.add(aoi)
    db.commit()
    db.refresh(aoi)
    return aoi


def get_active_aoi(db: Session, event_id: int) -> DisasterAOI | None:
    stmt = (
        select(DisasterAOI)
        .where(DisasterAOI.event_id == event_id)
        .order_by(DisasterAOI.created_at.desc())
        .limit(1)
    )
    return db.execute(stmt).scalars().first()


def get_aoi(db: Session, aoi_id: int) -> DisasterAOI | None:
    return db.get(DisasterAOI, aoi_id)


# --- Imagery ---------------------------------------------------------------


def add_imagery(db: Session, event_id: int, data: dict) -> SatelliteImagery:
    match = select(SatelliteImagery).where(
        SatelliteImagery.event_id == event_id,
        SatelliteImagery.phase == data["phase"],
        SatelliteImagery.acquisition_date == data["acquisition_date"],
        SatelliteImagery.satellite == data["satellite"],
        SatelliteImagery.source_kind == data.get("source_kind", "gee"),
    )
    if data.get("scene_id"):
        match = match.where(SatelliteImagery.scene_id == data["scene_id"])
    else:
        match = match.where(SatelliteImagery.data_source == data.get("data_source"))
    existing = db.execute(match.limit(1)).scalars().first()
    if existing is not None:
        if data.get("is_primary"):
            _clear_primary(db, event_id, existing.phase)
            existing.is_primary = True
            db.commit()
            db.refresh(existing)
        return existing
    img = SatelliteImagery(
        event_id=event_id,
        phase=data["phase"],
        satellite=data["satellite"],
        acquisition_date=data["acquisition_date"],
        sensor=data.get("sensor"),
        resolution_m=data.get("resolution_m"),
        cloud_coverage_pct=data.get("cloud_coverage_pct"),
        data_source=data.get("data_source"),
        scene_id=data.get("scene_id"),
        is_primary=bool(data.get("is_primary", False)),
        preview_tile_url=data.get("preview_tile_url"),
        source_kind=data.get("source_kind", "gee"),
        local_file_path=data.get("local_file_path"),
    )
    if img.is_primary:
        _clear_primary(db, event_id, img.phase)
    db.add(img)
    db.commit()
    db.refresh(img)
    return img


def set_preview_tile_url(db: Session, imagery_id: int, preview_tile_url: str) -> SatelliteImagery:
    """Fill in `preview_tile_url` after the row already exists - needed for
    source_kind="local_upload" rows, whose tile URL template embeds the row's
    own `imagery_id` (`.../imagery-tiles/{imagery_id}/{z}/{x}/{y}.png`) and
    so can't be known before `add_imagery` returns."""
    img = db.get(SatelliteImagery, imagery_id)
    if img is None:
        raise ValueError(f"Imagery {imagery_id} not found")
    img.preview_tile_url = preview_tile_url
    db.commit()
    db.refresh(img)
    return img


def _clear_primary(db: Session, event_id: int, phase: str) -> None:
    stmt = select(SatelliteImagery).where(
        SatelliteImagery.event_id == event_id, SatelliteImagery.phase == phase, SatelliteImagery.is_primary.is_(True)
    )
    for row in db.execute(stmt).scalars().all():
        row.is_primary = False


def set_primary_imagery(db: Session, event_id: int, imagery_id: int) -> SatelliteImagery:
    img = db.get(SatelliteImagery, imagery_id)
    if img is None or img.event_id != event_id:
        raise ValueError("Imagery not found for this event")
    _clear_primary(db, event_id, img.phase)
    img.is_primary = True
    db.commit()
    db.refresh(img)
    return img


def list_imagery(db: Session, event_id: int, phase: str | None = None) -> list[SatelliteImagery]:
    stmt = select(SatelliteImagery).where(SatelliteImagery.event_id == event_id)
    if phase:
        stmt = stmt.where(SatelliteImagery.phase == phase)
    stmt = stmt.order_by(SatelliteImagery.acquisition_date.asc())
    return list(db.execute(stmt).scalars().all())


def get_primary_imagery(db: Session, event_id: int, phase: str) -> SatelliteImagery | None:
    rows = list_imagery(db, event_id, phase)
    primary = [r for r in rows if r.is_primary]
    if primary:
        return primary[0]
    return rows[-1] if rows else None


def get_imagery(db: Session, imagery_id: int) -> SatelliteImagery | None:
    return db.get(SatelliteImagery, imagery_id)


# --- Analysis runs / results -----------------------------------------------


def create_run(db: Session, event_id: int, data: dict, created_by: int | None) -> AnalysisRun:
    # A new computation invalidates the previously published result for the
    # same event/model.  It must not remain visible while its replacement is
    # being processed.
    previous = db.execute(
        select(AnalysisRun, AnalysisResult)
        .join(AnalysisResult, AnalysisResult.run_id == AnalysisRun.id)
        .where(
            AnalysisRun.event_id == event_id,
            AnalysisRun.model_id == data["model_id"],
            AnalysisResult.is_published.is_(True),
        )
    ).all()
    for old_run, old_result in previous:
        old_result.is_published = False
        old_result.stale_reason = "A new analysis run was created for this model; revalidation required"
        if old_run.status == "published":
            old_run.status = "stale"
    run = AnalysisRun(
        event_id=event_id,
        model_id=data["model_id"],
        model_version=data.get("model_version"),
        aoi_id=data["aoi_id"],
        pre_imagery_id=data.get("pre_imagery_id"),
        post_imagery_id=data.get("post_imagery_id"),
        parameters=data.get("parameters") or {},
        status="queued",
        created_by=created_by,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def get_run(db: Session, run_id: int) -> AnalysisRun | None:
    return db.get(AnalysisRun, run_id)


def list_runs_for_event(db: Session, event_id: int) -> list[AnalysisRun]:
    stmt = select(AnalysisRun).where(AnalysisRun.event_id == event_id).order_by(AnalysisRun.created_at.desc())
    return list(db.execute(stmt).scalars().all())


def get_result_for_run(db: Session, run_id: int) -> AnalysisResult | None:
    stmt = select(AnalysisResult).where(AnalysisResult.run_id == run_id)
    return db.execute(stmt).scalars().first()


def upsert_result(db: Session, run_id: int, data: dict) -> AnalysisResult:
    """Replaces the previous result for a run on re-run (spec: "Re-run" keeps
    one current result per run, publish history tracked via
    `publication_version`, not one row per attempt)."""
    result = get_result_for_run(db, run_id)
    if result is None:
        result = AnalysisResult(run_id=run_id)
        db.add(result)
    result.tile_url = data.get("tile_url")
    result.statistics = data.get("statistics")
    result.features = data.get("features")
    result.legend = data.get("legend")
    result.confidence_summary = data.get("confidence_summary")
    result.coverage = data.get("coverage")
    result.quality_flags = data.get("quality_flags")
    result.review_reasons = data.get("review_reasons") or []
    result.provenance = data.get("provenance")
    result.validation_status = data.get("validation_status")
    result.limitations = data.get("limitations")
    result.stale_reason = None
    result.is_published = False
    db.commit()
    db.refresh(result)
    return result


def publish_result(db: Session, result: AnalysisResult, published_by: int | None) -> AnalysisResult:
    result.is_published = True
    result.stale_reason = None
    result.published_at = dt.datetime.now(dt.UTC)
    result.published_by = published_by
    result.publication_version = (result.publication_version or 0) + 1
    db.commit()
    db.refresh(result)
    return result


def unpublish_result(db: Session, result: AnalysisResult) -> AnalysisResult:
    result.is_published = False
    db.commit()
    db.refresh(result)
    return result


def list_published_analyses(db: Session, event_id: int) -> list[tuple[AnalysisRun, AnalysisResult]]:
    stmt = (
        select(AnalysisRun, AnalysisResult)
        .join(AnalysisResult, AnalysisResult.run_id == AnalysisRun.id)
        .where(AnalysisRun.event_id == event_id, AnalysisResult.is_published.is_(True),
               AnalysisRun.status.in_(["completed", "review_required", "published"]))
        .order_by(AnalysisRun.completed_at.desc())
    )
    return [(row[0], row[1]) for row in db.execute(stmt).all()]


def list_published_analyses_batch(
    db: Session, event_ids: list[int], model_id: str,
) -> dict[int, list[tuple[AnalysisRun, AnalysisResult, tuple[DisasterAOI | None, SatelliteImagery | None, SatelliteImagery | None]]]]:
    """Published runs of one model for many events, with the AOI and imagery each run was built from.

    Four queries however many events there are (runs, AOIs, imagery), instead of one set per event.
    Per event the order matches :func:`list_published_analyses` (newest first).
    """
    if not event_ids:
        return {}
    rows = db.execute(
        select(AnalysisRun, AnalysisResult)
        .join(AnalysisResult, AnalysisResult.run_id == AnalysisRun.id)
        .where(AnalysisRun.event_id.in_(event_ids), AnalysisRun.model_id == model_id,
               AnalysisResult.is_published.is_(True),
               AnalysisRun.status.in_(["completed", "review_required", "published"]))
        .order_by(AnalysisRun.completed_at.desc())
    ).all()
    aoi_ids = {run.aoi_id for run, _ in rows if isinstance(run.aoi_id, int)}
    imagery_ids = {value for run, _ in rows for value in (run.pre_imagery_id, run.post_imagery_id) if isinstance(value, int)}
    aois = {row.id: row for row in db.scalars(select(DisasterAOI).where(DisasterAOI.id.in_(aoi_ids)))} if aoi_ids else {}
    imagery = ({row.id: row for row in db.scalars(select(SatelliteImagery).where(SatelliteImagery.id.in_(imagery_ids)))}
               if imagery_ids else {})
    grouped: dict[int, list] = {}
    for run, result in rows:
        inputs = (
            aois.get(run.aoi_id) if run.aoi_id is not None else None,
            imagery.get(run.pre_imagery_id) if run.pre_imagery_id is not None else None,
            imagery.get(run.post_imagery_id) if run.post_imagery_id is not None else None,
        )
        grouped.setdefault(run.event_id, []).append((run, result, inputs))
    return grouped


def get_published_analysis(db: Session, event_id: int, model_id: str) -> tuple[AnalysisRun, AnalysisResult] | None:
    for run, result in list_published_analyses(db, event_id):
        if run.model_id == model_id:
            return run, result
    return None


# --- Hotspots ----------------------------------------------------------------


def create_hotspot(db: Session, event_id: int, data: dict, created_by: int | None) -> Hotspot:
    hotspot = Hotspot(
        event_id=event_id,
        analysis_result_id=data.get("analysis_result_id"),
        name=data["name"],
        impact_level=data["impact_level"],
        geojson=data["geojson"],
        stats=data.get("stats"),
        is_published=bool(data.get("is_published", False)),
        created_by=created_by,
    )
    db.add(hotspot)
    db.commit()
    db.refresh(hotspot)
    return hotspot


def list_hotspots(db: Session, event_id: int, published_only: bool) -> list[Hotspot]:
    stmt = select(Hotspot).where(Hotspot.event_id == event_id)
    if published_only:
        stmt = stmt.where(Hotspot.is_published.is_(True))
    return list(db.execute(stmt).scalars().all())
