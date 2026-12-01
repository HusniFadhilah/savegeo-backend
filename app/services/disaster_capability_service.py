"""Capability and publication checks for persisted disaster analyses.

The registry is intentionally descriptive: an enabled method can still be an
indicator-only method and must not be presented as a trained damage model.
This module is the single validation boundary shared by admin and public
disaster routes.  It contains no Earth Engine calls, so it is safe to use in
catalog audits and unit tests.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, cast

from app.registries.disaster_model_registry import get_model, list_models


@dataclass(frozen=True)
class CapabilityCheck:
    allowed: bool
    status: str
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "status": self.status,
            "reasons": list(self.reasons),
        }


def _normalise(value: object) -> str:
    return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())


def _source_kind(image: object) -> str:
    return str(getattr(image, "source_kind", "gee") or "gee").casefold()


def _sensor_text(image: object) -> str:
    return _normalise(
        " ".join(
            str(getattr(image, field, "") or "")
            for field in ("satellite", "sensor", "data_source")
        )
    )


def _contains_sensor(text: str, accepted: Iterable[str]) -> bool:
    return any(_normalise(alias) in text for alias in accepted)


def model_state(model: dict | None) -> str:
    """Map registry metadata to the honest user-facing capability state."""
    if not model or not model.get("enabled"):
        return "not_available"
    if model.get("validation_status") in {"review_required", "method_validation_only"}:
        return "review_required" if model.get("validation_status") == "review_required" else "indicator_only"
    if not model.get("damage_model", False):
        return "indicator_only"
    return "validated"


def check_inputs(
    model_id: str,
    event: object | None,
    aoi: object | None,
    pre_imagery: object | None,
    post_imagery: object | None,
) -> CapabilityCheck:
    """Validate registry compatibility without contacting an external source."""
    model = get_model(model_id)
    if not model:
        return CapabilityCheck(False, "not_available", (f"Model {model_id} tidak terdaftar",))
    if not model.get("enabled"):
        reason = model.get("availability_reason") or model.get("description") or "Implementasi model belum tersedia"
        return CapabilityCheck(False, "not_available", (reason,))
    if event is None:
        return CapabilityCheck(False, "not_available", ("Event tidak tersedia",))

    reasons: list[str] = []
    disaster_type = getattr(event, "disaster_type", None)
    if disaster_type not in model.get("disaster_types", []):
        reasons.append(f"Model tidak mendukung jenis bencana {disaster_type}")
    if aoi is None or not getattr(aoi, "geojson", None):
        reasons.append("AOI belum tersedia atau kosong")
    elif getattr(event, "id", None) is not None and getattr(aoi, "event_id", None) not in (None, getattr(event, "id", None)):
        reasons.append("AOI berasal dari event lain")

    required_phases = []
    if model.get("requires_pre", False):
        required_phases.append(("pre", pre_imagery))
    if model.get("requires_post", False):
        required_phases.append(("post", post_imagery))

    for phase, image in required_phases:
        if image is None:
            reasons.append(f"Imagery {phase} belum tersedia")
            continue
        if getattr(image, "phase", None) != phase:
            reasons.append(f"Imagery {phase} berasal dari fase yang salah")
        if getattr(event, "id", None) is not None and getattr(image, "event_id", None) not in (None, getattr(event, "id", None)):
            reasons.append(f"Imagery {phase} berasal dari event lain")
        source_kind = _source_kind(image)
        if source_kind not in {str(v).casefold() for v in model.get("accepted_source_kind", [])}:
            reasons.append(
                f"Source kind {source_kind} tidak kompatibel; diterima: "
                f"{', '.join(model.get('accepted_source_kind', []))}"
            )
        sensor_text = _sensor_text(image)
        if model.get("accepted_sensors") and not _contains_sensor(sensor_text, model["accepted_sensors"]):
            reasons.append(
                f"Sensor imagery {phase} tidak kompatibel; diterima: "
                f"{', '.join(model.get('accepted_sensors', []))}"
            )
        if not getattr(image, "acquisition_date", None):
            reasons.append(f"Tanggal imagery {phase} tidak tersedia")
        resolution = model.get("resolution_m")
        image_resolution = getattr(image, "resolution_m", None)
        if resolution is not None and image_resolution is None:
            reasons.append(f"Metadata resolusi imagery {phase} belum tersedia; model memerlukan {resolution} m")
        elif resolution is not None and image_resolution is not None and float(image_resolution) != float(resolution):
            reasons.append(f"Resolusi imagery {phase} harus {resolution} m")

    if pre_imagery is not None and post_imagery is not None:
        pre_date = getattr(pre_imagery, "acquisition_date", None)
        post_date = getattr(post_imagery, "acquisition_date", None)
        if pre_date and post_date and pre_date >= post_date:
            reasons.append("Tanggal pre harus lebih awal dari post")

    if reasons:
        incompatible = any(
            phrase in reason
            for reason in reasons
                for phrase in ("mendukung", "kompatibel", "Source kind", "Sensor imagery", "Resolusi")
        )
        return CapabilityCheck(False, "incompatible_input" if incompatible else "not_available", tuple(reasons))
    return CapabilityCheck(True, model_state(model), ())


def build_input_fingerprint(
    event: object,
    aoi: object,
    pre_imagery: object | None,
    post_imagery: object | None,
    model: dict,
    parameters: dict | None = None,
) -> str:
    """Stable cache/provenance key for the actual inputs used by a run."""
    payload = {
        "event_id": getattr(event, "id", None),
        "aoi_id": getattr(aoi, "id", None),
        "pre_imagery_id": getattr(pre_imagery, "id", None),
        "post_imagery_id": getattr(post_imagery, "id", None),
        "aoi_geojson": getattr(aoi, "geojson", None),
        "model_id": model.get("model_id"),
        "model_version": model.get("version"),
        "parameters": parameters or {},
        "imagery": [
            {
                "id": getattr(image, "id", None),
                "phase": getattr(image, "phase", None),
                "source_kind": getattr(image, "source_kind", None),
                "satellite": getattr(image, "satellite", None),
                "sensor": getattr(image, "sensor", None),
                "date": getattr(getattr(image, "acquisition_date", None), "isoformat", lambda: None)(),
                "resolution_m": getattr(image, "resolution_m", None),
            }
            for image in (pre_imagery, post_imagery)
            if image is not None
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def build_provenance(
    event: object,
    aoi: object,
    pre_imagery: object | None,
    post_imagery: object | None,
    model: dict,
    *,
    parameters: dict | None = None,
    validation_status: str | None = None,
) -> dict[str, Any]:
    images = [image for image in (pre_imagery, post_imagery) if image is not None]
    params = parameters or {}
    resolutions: list[float] = []
    for image in images:
        resolution_value = getattr(image, "resolution_m", None)
        if isinstance(resolution_value, (int, float)) and not isinstance(resolution_value, bool):
            resolutions.append(float(resolution_value))
    acquisition_dates = {
        getattr(image, "phase", "image"): getattr(getattr(image, "acquisition_date", None), "isoformat", lambda: None)()
        for image in images
    }
    return {
        "event_id": getattr(event, "id", None),
        "aoi_id": getattr(aoi, "id", None),
        "pre_imagery_id": getattr(pre_imagery, "id", None),
        "post_imagery_id": getattr(post_imagery, "id", None),
        "aoi_fingerprint": build_input_fingerprint(event, aoi, None, None, model, parameters),
        "imagery": [
            {
                "id": getattr(image, "id", None),
                "phase": getattr(image, "phase", None),
                "sensor": getattr(image, "sensor", None) or getattr(image, "satellite", None),
                "satellite": getattr(image, "satellite", None),
                "source_kind": getattr(image, "source_kind", None),
                "acquisition_date": (
                    getattr(getattr(image, "acquisition_date", None), "isoformat", lambda: None)()
                ),
                "resolution_m": getattr(image, "resolution_m", None),
                "cloud_coverage_pct": getattr(image, "cloud_coverage_pct", None),
                "scene_id": getattr(image, "scene_id", None),
            }
            for image in images
        ],
        "source_ids": [getattr(image, "id", None) for image in images],
        "source_kind": sorted({_source_kind(image) for image in images}),
        "sensor": sorted({_sensor_text(image) for image in images}),
        "model_id": model.get("model_id"),
        "model_version": model.get("version"),
        "parameters": params,
        "threshold": params.get("threshold", model.get("data_threshold")),
        "resolution": params.get("resolution_m") or model.get("resolution_m") or (max(resolutions) if resolutions else None),
        "crs": params.get("crs") or "sensor-native-grid",
        "source_datasets": list(model.get("data_dependencies", [])),
        "acquisition_dates": acquisition_dates,
        "generated_at": dt.datetime.now(dt.UTC).isoformat(),
        "quality_flags": params.get("quality_flags", {}),
        "input_fingerprint": build_input_fingerprint(event, aoi, pre_imagery, post_imagery, model, params),
        "validation_status": validation_status or model_state(model),
        "limitations": list(model.get("limitations", [])),
    }


def validate_persisted_result(
    db,
    event: object,
    run: object,
    result: object,
    *,
    require_published: bool = True,
    current_inputs: tuple[object | None, object | None, object | None] | None = None,
    has_features_override: bool | None = None,
) -> CapabilityCheck:
    """Re-check a result at read/publish time; registry changes invalidate old output."""
    model = get_model(getattr(run, "model_id", ""))
    if not model or not model.get("enabled"):
        return CapabilityCheck(False, "not_available", ("Model hasil sudah tidak tersedia",))
    if getattr(run, "status", None) == "stale":
        return CapabilityCheck(False, "stale", ("Analysis run ditandai stale dan harus dihitung ulang",))
    if require_published and not getattr(result, "is_published", False):
        return CapabilityCheck(False, "not_available", ("Hasil belum dipublikasikan",))
    has_statistics = bool(getattr(result, "statistics", None))
    has_output = bool(getattr(result, "tile_url", None))
    if model.get("output_type") == "feature_collection" or str(model.get("output_type", "")).startswith("polygon"):
        has_features = (
            has_features_override
            if has_features_override is not None
            else bool(getattr(result, "features", None))
        )
        has_output = has_output or has_features
    if not has_statistics or not has_output:
        return CapabilityCheck(False, "not_available", ("Output atau statistik hasil belum lengkap",))
    if getattr(run, "status", None) not in {"completed", "review_required", "published"}:
        return CapabilityCheck(False, "not_available", ("Analisis belum selesai",))
    provenance = getattr(result, "provenance", None) or {}
    required = {
        "event_id", "aoi_id", "pre_imagery_id", "post_imagery_id", "imagery", "model_id", "model_version", "input_fingerprint",
        "source_datasets", "acquisition_dates", "parameters", "threshold", "resolution", "crs",
        "generated_at", "quality_flags", "limitations",
    }
    missing = sorted(required.difference(provenance))
    if missing:
        return CapabilityCheck(False, "stale", (f"Provenance tidak lengkap: {', '.join(missing)}",))
    if provenance.get("event_id") != getattr(event, "id", None):
        return CapabilityCheck(False, "stale", ("Provenance event tidak cocok",))
    if provenance.get("model_id") != model.get("model_id") or provenance.get("model_version") != model.get("version"):
        return CapabilityCheck(False, "stale", ("Versi model hasil berbeda dari registry",))

    from app.repositories import disaster_repo

    if current_inputs is None:
        aoi_id = getattr(run, "aoi_id", None)
        pre_id = getattr(run, "pre_imagery_id", None)
        post_id = getattr(run, "post_imagery_id", None)
        aoi = disaster_repo.get_aoi(db, aoi_id) if isinstance(aoi_id, int) else None
        pre = disaster_repo.get_imagery(db, pre_id) if isinstance(pre_id, int) else None
        post = disaster_repo.get_imagery(db, post_id) if isinstance(post_id, int) else None
    else:
        aoi, pre, post = cast(Any, current_inputs)
    inputs = check_inputs(model["model_id"], event, aoi, pre, post)
    if not inputs.allowed:
        return inputs
    current_fingerprint = build_input_fingerprint(
        event, aoi, pre, post, model, getattr(run, "parameters", None)
    )
    if provenance.get("input_fingerprint") != current_fingerprint:
        return CapabilityCheck(False, "stale", ("Input imagery atau AOI berubah; hasil harus dihitung ulang",))
    coverage = getattr(result, "coverage", None) or (getattr(result, "statistics", None) or {}).get("coverage")
    if coverage is not None:
        coverage_pct = coverage.get("coverage_pct")
        if coverage_pct is not None and (isinstance(coverage_pct, bool) or not isinstance(coverage_pct, (int, float)) or not math.isfinite(coverage_pct) or not 0 < coverage_pct <= 100.5):
            return CapabilityCheck(False, "review_required", ("Coverage valid tidak tersedia; hasil tidak dapat dipublikasikan",))
    return CapabilityCheck(True, inputs.status, ())


def event_publication_check(db, event: object) -> CapabilityCheck:
    """Check the minimum event contract before an admin marks it published."""
    from app.repositories import disaster_repo

    if getattr(event, "disaster_type", None) == "forest_fire":
        # The wildfire explorer is sourced from persisted hotspot detections
        # and administrative boundaries. It does not depend on an AOI or a
        # conventional pre/post-image analysis result, so applying that
        # publication gate would make valid monitoring events unpublishable.
        from app.services import wildfire_hotspot_service

        wildfire_reasons: list[str] = []
        if not getattr(event, "name", None) or not getattr(event, "disaster_type", None):
            wildfire_reasons.append("Metadata kejadian belum lengkap")
        if not getattr(event, "source", None) and not getattr(event, "source_ids", None):
            wildfire_reasons.append("Sumber resmi kejadian belum tersedia")
        if not getattr(event, "slug", None):
            wildfire_reasons.append("Slug kejadian karhutla belum tersedia")
        if not (getattr(event, "start_date", None) or getattr(event, "monitoring_from", None)):
            wildfire_reasons.append("Periode pemantauan kejadian belum tersedia")

        provinces = getattr(event, "province", None) or []
        province_codes = getattr(event, "province_codes", None) or []
        if not provinces or not province_codes or len(provinces) != len(province_codes):
            wildfire_reasons.append("Cakupan provinsi dan kode batas wilayah belum lengkap")
        if not getattr(event, "boundary_source", None):
            wildfire_reasons.append("Sumber batas administrasi belum tersedia")
        if not getattr(event, "methodology", None):
            wildfire_reasons.append("Metodologi pemantauan belum tersedia")
        if not (
            getattr(event, "last_data_at", None)
            or getattr(event, "hotspot_last_synced_at", None)
        ):
            wildfire_reasons.append("Waktu pembaruan hotspot belum tersedia")
        event_id = getattr(event, "id", None)
        if not isinstance(event_id, int) or not wildfire_hotspot_service.has_event_rows(db, event_id):
            wildfire_reasons.append("Data hotspot terverifikasi belum tersedia")

        if wildfire_reasons:
            return CapabilityCheck(False, "not_available", tuple(wildfire_reasons))
        return CapabilityCheck(True, "validated", ())

    reasons: list[str] = []
    if not getattr(event, "name", None) or not getattr(event, "disaster_type", None):
        reasons.append("Metadata kejadian belum lengkap")
    if not getattr(event, "source", None) and not getattr(event, "source_ids", None):
        reasons.append("Sumber resmi kejadian belum tersedia")
    event_id = getattr(event, "id", None)
    if not isinstance(event_id, int):
        return CapabilityCheck(False, "not_available", ("ID event tidak valid",))
    aoi = disaster_repo.get_active_aoi(db, event_id)
    if aoi is None or not aoi.geojson:
        reasons.append("AOI belum tersedia")
    published_or_completed = False
    for run in disaster_repo.list_runs_for_event(db, event_id):
        if getattr(run, "status", None) not in {"completed", "review_required", "published"}:
            continue
        run_id = getattr(run, "id", None)
        result = disaster_repo.get_result_for_run(db, run_id) if isinstance(run_id, int) else None
        if result and result.statistics and (result.tile_url or result.features):
            result_check = validate_persisted_result(db, event, run, result, require_published=False)
            if not result_check.allowed:
                reasons.extend(result_check.reasons)
                continue
            published_or_completed = True
            break
    if not published_or_completed:
        reasons.append("Belum ada hasil analisis selesai dengan statistik dan tile valid")
    if reasons:
        return CapabilityCheck(False, "not_available", tuple(reasons))
    return CapabilityCheck(True, "validated", ())


def readiness_matrix(db, event: object) -> dict[str, dict[str, Any]]:
    from app.repositories import disaster_repo

    event_id = getattr(event, "id", None)
    if not isinstance(event_id, int):
        return {
            model["model_id"]: {"status": "not_available", "allowed": False, "reasons": ["ID event tidak valid"]}
            for model in list_models()
        }
    aoi = disaster_repo.get_active_aoi(db, event_id)
    pre = disaster_repo.get_primary_imagery(db, event_id, "pre")
    post = disaster_repo.get_primary_imagery(db, event_id, "post")
    runs = disaster_repo.list_runs_for_event(db, event_id)
    compatible = []
    reasons: list[str] = []
    for model in (
        get_model(getattr(run, "model_id", "")) for run in runs
    ):
        if model:
            check = check_inputs(model["model_id"], event, aoi, pre, post)
            compatible.append(check.allowed)
            reasons.extend(check.reasons)
    metadata_ready = bool(getattr(event, "name", None) and getattr(event, "disaster_type", None))
    source_ready = bool(getattr(event, "source", None) or getattr(event, "source_ids", None))
    def has_statistics(run_id: int) -> bool:
        stored = disaster_repo.get_result_for_run(db, run_id)
        return bool(stored and stored.statistics)

    result_ready = any(
        has_statistics(run.id)
        for run in runs
        if run.status in {"completed", "review_required", "published"}
    )
    matrix = {
        "metadata_event": {"status": "ready" if metadata_ready else "missing", "reasons": [] if metadata_ready else ["Nama dan jenis bencana wajib diisi"]},
        "official_source": {"status": "ready" if source_ready else "missing", "reasons": [] if source_ready else ["Sumber resmi belum diisi"]},
        "aoi": {"status": "ready" if aoi else "missing", "reasons": [] if aoi else ["AOI belum dibuat"]},
        "imagery_pre": {"status": "ready" if pre else "missing", "reasons": [] if pre else ["Imagery pre belum tersedia"]},
        "imagery_post": {"status": "ready" if post else "missing", "reasons": [] if post else ["Imagery post belum tersedia"]},
        "compatible_model": {"status": "ready" if any(compatible) else "unavailable", "reasons": reasons},
        "qc": {"status": "passed" if result_ready else "review_required", "reasons": [] if result_ready else ["Belum ada hasil dengan statistik valid"]},
        "publication": {"status": "allowed" if event_publication_check(db, event).allowed else "blocked", "reasons": list(event_publication_check(db, event).reasons)},
    }
    # Earthquake readiness must show the real local-raster gate.  A BlackSky
    # upload can be valid input while the damage model itself is still absent;
    # keeping those states separate prevents an imagery upload from looking
    # like a validated building-damage result.
    if getattr(event, "disaster_type", None) == "earthquake":
        matrix["local_imagery_pre"] = _local_imagery_check(pre)
        matrix["local_imagery_post"] = _local_imagery_check(post)
        matrix["damage_model"] = {
            "status": "unavailable",
            "reasons": ["Model kerusakan bangunan tervalidasi belum tersedia; hasil hanya boleh candidate_damage setelah review."],
        }
    elif getattr(event, "disaster_type", None) == "landslide":
        matrix["domain_capability"] = {
            "status": "unavailable",
            "reasons": ["Workflow longsor multi-sumber belum tersedia sebagai AnalysisRun."],
        }
        matrix["required_dependencies"] = {
            "status": "missing",
            "reasons": ["Memerlukan pasangan SAR/optical, DEM/slope, hujan, dan inventory longsor resmi."],
        }
    return matrix


def _local_imagery_check(image: object | None) -> dict[str, Any]:
    if image is None:
        return {"status": "missing", "reasons": ["Imagery lokal belum tersedia"]}
    if _source_kind(image) != "local_upload":
        return {"status": "review_required", "reasons": ["Imagery bukan local_upload; metadata raster lokal belum dapat diperiksa"]}
    stored_path = getattr(image, "local_file_path", None)
    if not stored_path:
        return {"status": "missing", "reasons": ["local_file_path belum tersimpan"]}
    try:
        from app.services.local_imagery_tile_service import resolve_local_raster_path
        import rasterio

        path = resolve_local_raster_path(stored_path)
        with rasterio.open(path) as raster:
            reasons = []
            if raster.crs is None:
                reasons.append("CRS raster belum tersedia")
            if raster.count < 1 or raster.width < 2 or raster.height < 2:
                reasons.append("Dimensi atau band raster tidak valid")
            if raster.transform.is_identity:
                reasons.append("Georeferencing raster belum tersedia")
            return {"status": "ready" if not reasons else "review_required", "reasons": reasons}
    except FileNotFoundError:
        return {"status": "missing", "reasons": ["File raster lokal tidak ditemukan"]}
    except Exception:
        return {"status": "review_required", "reasons": ["Raster lokal tidak dapat diinspeksi; cek CRS, georeferencing, dan band"]}
