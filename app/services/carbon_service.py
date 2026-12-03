"""Carbon dataset discovery helpers — DB + registry lookups only, no GEE calls —
plus (appended below) the GEE-heavy carbon analysis route-body logic.

Discovery helpers ported from legacy `app.py::get_carbon_dataset_list` /
`_active_carbon_model_compatibility`. Analysis helpers ported from legacy
`app.py::calculate_carbon_summary_for_year` (lines ~1623-1679) and the
`/api/analyze/carbon*` route bodies (lines ~2765-3370).
"""
from __future__ import annotations

import itertools
import json
import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

import ee
import requests
from sqlalchemy.orm import Session

from app.core.public_http import public_http

from app.db.models.uploaded_model import UploadedModel
from app.inference.carbon_inference import CarbonInferenceEngine
from app.inference.carbon_inference_local import LocalCarbonInferenceEngine
from app.providers.external_carbon_provider import ExternalRasterProvider
from app.registries import model_compatibility
from app.registries.carbon_pool_models import get_builtin_carbon_model
from app.registries.granite_biomass_registry import MODEL_NAME as GRANITE_BIOMASS_MODEL_NAME
from app.registries.carbon_dataset_registry import (
    CARBON_ARCGIS_REGISTRY,
    CARBON_DATASET_REGISTRY,
    CARBON_EXTERNAL_REGISTRY,
    get_arcgis_carbon_meta,
    get_dataset_meta,
    get_external_carbon_meta,
    is_arcgis_carbon_dataset,
    is_external_carbon_dataset,
    list_dataset_keys,
    load_carbon_reference_ee,
    load_external_carbon_reference_ee,
)
from app.repositories import dataset_repo
from app.repositories.uploaded_model_repo import get_active_model_path
from app.services import config_service
from app.services.carbon_map_grid import WEB_MAP_CRS, apply_carbon_map_grid
from app.services.model_catalog_service import list_carbon_models
from app.services.arcgis_helpers import (
    _arcgis_carbon_reference_stats,
    _estimated_carbon_vis_params,
    _gee_visualize_params,
)
from app.services.gee_common import (
    AnalysisError,
    create_geometry_from_payload,
    geojson_to_ee_geometry,
    geometry_area_ha,
    resolve_cloud_mask_technique,
)

logger = logging.getLogger(__name__)
_DATASET_HEALTH_CACHE: dict[str, tuple[float, dict]] = {}


def _chloris_source_note(source: str | None) -> str:
    """Describe the raster actually used without exposing signed or private URLs."""
    notes = {
        "chloris_reporting_unit": "Sumber: GeoTIFF Chloris berlisensi; cakupan mengikuti area reporting unit.",
        "direct_env_url": "Sumber: URL GeoTIFF Chloris yang dikonfigurasi di server.",
        "planetary_computer_stac": (
            "Sumber: koleksi Chloris-Biomass di Microsoft Planetary Computer "
            "(2003–2019, sekitar 4,6 km; lisensi CC BY-NC-SA 4.0)."
        ),
        "registry_raster_url": "Sumber: raster_url Chloris yang dikonfigurasi di registry.",
    }
    return notes.get(
        source or "",
        "Sumber raster dipasang sebagai konfigurasi Chloris di server; periksa URL sumber di konfigurasi backend.",
    )


def get_direct_carbon_reference_layer(
    dataset_key: str,
    dataset_year: int = 2020,
    vis_min: float | None = None,
    vis_max: float | None = None,
    vis_palette: list[str] | None = None,
    use_public_chloris_tiles: bool = False,
) -> dict:
    """Build a global reference tile layer without AOI statistics/model inference.

    AOI remains required for summaries and totals, but a reference raster can
    be viewed globally using its native COG, ArcGIS, Earth Engine, or public
    Planetary Computer tiles when Earth Engine is unavailable for Chloris.
    """
    from app.services.arcgis_helpers import _gee_visualize_params

    meta = get_dataset_meta(dataset_key, dataset_year)
    if meta.get("ingestion_method") == "mask_only":
        replacement_key = meta.get("replacement_key")
        if replacement_key and replacement_key != dataset_key:
            replacement_layer = get_direct_carbon_reference_layer(
                replacement_key,
                dataset_year,
                vis_min=vis_min,
                vis_max=vis_max,
                vis_palette=vis_palette,
                use_public_chloris_tiles=use_public_chloris_tiles,
            )
            replacement_layer["requested_dataset"] = dataset_key
            replacement_layer["load_note"] = (
                str(meta.get("name") or dataset_key)
                + " hanya menyediakan mask extent mangrove, bukan raster AGB/densitas karbon. "
                + "Layer diganti otomatis ke " + str(replacement_key) + "."
            )
            return replacement_layer
        detail = "Dataset " + str(meta.get("name") or dataset_key) + " hanya menyediakan mask extent mangrove, bukan raster AGB atau densitas karbon."
        raise AnalysisError(detail, 422)
    available_years = meta.get("available_years")
    if dataset_key == "CHLORIS_AGB_STOCK" and dataset_year not in (available_years or []):
        from app.services.chloris_service import ChlorisUnavailableError, resolve_chloris_download

        try:
            resolve_chloris_download(year=dataset_year)
        except ChlorisUnavailableError as exc:
            raise AnalysisError(str(exc), 422) from exc
    if available_years and dataset_year not in available_years:
        raise AnalysisError(
            f"Tahun {dataset_year} tidak tersedia untuk {dataset_key}. Pilih salah satu: {', '.join(map(str, available_years))}.",
            422,
        )
    selectable_year = bool(meta.get("is_temporal") or meta.get("mask_lossyear"))
    if selectable_year and not available_years:
        year_range = meta.get("year_range")
        if year_range and not year_range[0] <= dataset_year <= year_range[1]:
            raise AnalysisError(f"Tahun {dataset_year} di luar cakupan {dataset_key}.", 422)
    effective_year = meta.get("source_period") if meta.get("periods") else dataset_year if available_years or selectable_year else meta.get("year")
    source_year = effective_year if isinstance(effective_year, int) else dataset_year
    ingestion = meta.get("ingestion_method")
    tile_url = None
    source = None
    if ingestion == "cog_rasterio":
        tile_query = [f"year={source_year}"]
        if vis_min is not None:
            tile_query.append(f"min={vis_min}")
        if vis_max is not None:
            tile_query.append(f"max={vis_max}")
        tile_url = (
            f"/api/carbon/reference-tiles/{dataset_key}/{{z}}/{{x}}/{{y}}.png?"
            + "&".join(tile_query)
        )
    elif ingestion == "soilgrids_rest":
        # SoilGrids is sampled through REST and has no global tile endpoint.
        # Still return a successful metadata-only direct-load response.
        tile_url = None
    elif ingestion == "chloris_downloads_index":
        from app.services.chloris_service import (
            ChlorisUnavailableError, resolve_chloris_download, resolve_planetary_computer_tile_url,
        )

        lo = vis_min if vis_min is not None else meta.get("vis_min", 0)
        hi = vis_max if vis_max is not None else meta.get("vis_max", 300)
        try:
            if source_year in meta.get("licensed_available_years", []):
                download = resolve_chloris_download(year=source_year)
                source = download.metadata.get("source")
                tile_url = (
                    "/api/carbon/chloris/reference-tiles/{z}/{x}/{y}.png"
                    f"?year={source_year}&min={lo}&max={hi}"
                )
            else:
                source = "planetary_computer_stac"
                tile_url = resolve_planetary_computer_tile_url(
                    year=source_year, vis_min=lo, vis_max=hi, carbon_fraction=0.47,
                )
        except ChlorisUnavailableError as exc:
            raise AnalysisError(str(exc), 422) from exc
    elif dataset_key in CARBON_ARCGIS_REGISTRY:
        tile_query = [f"year={source_year}"]
        if vis_min is not None:
            tile_query.append(f"min={vis_min}")
        if vis_max is not None:
            tile_query.append(f"max={vis_max}")
        tile_url = (
            f"/api/arcgis/tiles/{dataset_key}/{{z}}/{{y}}/{{x}}?"
            + "&".join(tile_query)
        )
    else:
        if ingestion in {"cloud_geotiff_ee", "chloris_downloads_index"}:
            if ingestion == "chloris_downloads_index":
                image, source_metadata = load_external_carbon_reference_ee(
                    dataset_key, source_year, roi=None, return_metadata=True
                )
                source = source_metadata.get("source")
            else:
                image = load_external_carbon_reference_ee(dataset_key, source_year, roi=None)
        elif dataset_key in CARBON_DATASET_REGISTRY:
            image = load_carbon_reference_ee(dataset_key, source_year, roi=None)
        else:
            raise AnalysisError(f"Dataset '{dataset_key}' tidak mendukung pemuatan langsung.", 422)
        vis = {
            "min": vis_min if vis_min is not None else meta.get("vis_min", 0),
            "max": vis_max if vis_max is not None else meta.get("vis_max", 300),
            "palette": vis_palette or meta.get("vis_palette") or ["440154", "fde725"],
        }
        map_id = image.getMapId(_gee_visualize_params(vis))
        tile_url = map_id["tile_fetcher"].url_format

    return {
        "dataset": dataset_key,
        "dataset_name": meta.get("name") or meta.get("full_name") or dataset_key,
        "full_name": meta.get("full_name"),
        "tile_url": tile_url,
        "year": effective_year,
        "requested_year": dataset_year,
        "effective_year": effective_year,
        "available_years": available_years,
        "resolution": meta.get("resolution"),
        "unit": meta.get("unit"),
        "target_pool": meta.get("target_pool"),
        "quantity": meta.get("quantity"),
        "depth_cm": meta.get("depth_cm"),
        "source_period": meta.get("source_period"),
        "source_url": meta.get("source_url"),
        "provider_type": meta.get("provider_type"),
        "vis_params": {
            "min": vis_min if vis_min is not None else meta.get("vis_min", 0),
            "max": vis_max if vis_max is not None else meta.get("vis_max", 300),
            "palette": vis_palette or meta.get("vis_palette") or [],
        },
        "direct": True,
        "statistics_available": False,
        **({"source": source, "load_note": _chloris_source_note(source)} if ingestion == "chloris_downloads_index" else {}),
        **({
            "load_note": (
                "SoilGrids tidak menyediakan tile global; pilih AOI dan jalankan mode "
                "referensi untuk statistik sampling."
            )
        } if ingestion == "soilgrids_rest" else {}),
    }


def active_carbon_model_compatibility(db: Session) -> dict[str, list[str]]:
    """Return active carbon model names grouped by compatible reference dataset key."""
    grouped: dict[str, list[str]] = {}
    for model in list_carbon_models(db):
        meta = model.get("metadata_json") or {}
        for dataset_key in model_compatibility.get_compatible_datasets(meta):
            names = grouped.setdefault(dataset_key, [])
            name = model.get("name")
            if isinstance(name, str) and name not in names:
                names.append(name)
    return grouped


def get_carbon_dataset_list(
    db: Session, provider: str | None = None, require_model: bool = True
) -> list[dict]:
    """Return carbon reference datasets suitable for analysis dropdowns.

    Applies the `datasets` table admin-override layer (deactivate / rename /
    re-describe a dataset without a redeploy) - see app/repositories/dataset_repo.py.
    A dataset with no DB row behaves exactly as before this layer existed.
    """
    compatible_models = active_carbon_model_compatibility(db)
    overrides = dataset_repo.get_overrides_by_key(db, "carbon")
    ordered_keys = (
        list_dataset_keys()
        + list(CARBON_ARCGIS_REGISTRY.keys())
        + list(CARBON_EXTERNAL_REGISTRY.keys())
    )

    result = []
    seen = set()
    for key in ordered_keys:
        if key in seen:
            continue
        seen.add(key)

        model_names = compatible_models.get(key, [])
        if require_model and not model_names:
            continue

        overridden = dataset_repo.apply_override(get_dataset_meta(key), overrides.get(key))
        if overridden is None:
            continue  # admin deactivated this dataset
        meta = overridden
        # Extent masks are useful as spatial filters, but are not carbon-density
        # references and must not appear in the stock-estimation dataset picker.
        if meta.get("ingestion_method") == "mask_only":
            continue
        if meta.get("deprecated"):
            continue
        runtime_status = _dataset_runtime_status(key, meta)
        if not runtime_status["is_configured"]:
            continue

        provider_type = meta.get("provider_type")
        if not provider_type:
            provider_type = "gee_official" if key in CARBON_DATASET_REGISTRY else "external_raster"

        if provider is not None:
            if provider == "arcgis" and not provider_type.startswith("arcgis"):
                continue
            if provider != "arcgis" and provider != provider_type:
                continue

        result.append({
            "key": key,
            "name": meta.get("name"),
            "full_name": meta.get("full_name"),
            "module": "carbon",
            "provider_type": provider_type,
            "ingestion_method": meta.get("ingestion_method"),
            "reference_only_capable": meta.get("ingestion_method") in {"cog_rasterio", "soilgrids_rest", "cloud_geotiff_ee", "chloris_downloads_index"} or key in CARBON_ARCGIS_REGISTRY or key in CARBON_DATASET_REGISTRY,
            "unit": meta.get("unit"),
            "target_pool": meta.get("target_pool"),
            "quantity": meta.get("quantity"),
            "depth_cm": meta.get("depth_cm"),
            "source_period": meta.get("source_period"),
            "source_url": meta.get("source_url"),
            "product_version": meta.get("product_version"),
            "periods": meta.get("periods"),
            "resolution": meta.get("resolution"),
            "year": meta.get("year"),
            "year_range": meta.get("year_range"),
            "available_years": meta.get("available_years"),
            **({
                "licensed_available_years": meta.get("licensed_available_years", []),
                "public_available_years": meta.get("public_available_years", []),
                "licensed_product_year_range": meta.get("licensed_product_year_range"),
                "configuration_note": meta.get("configuration_note"),
            } if key == "CHLORIS_AGB_STOCK" else {}),
            "selection_year": meta.get("year") if isinstance(meta.get("year"), int) else (
                CARBON_DATASET_REGISTRY.get(key)
                or CARBON_ARCGIS_REGISTRY.get(key)
                or CARBON_EXTERNAL_REGISTRY.get(key)
                or {}
            ).get("year"),
            "year_selectable": bool(meta.get("available_years") or meta.get("is_temporal") or meta.get("mask_lossyear")),
            "deprecated": bool(meta.get("deprecated", False)),
            "replacement_key": meta.get("replacement_key"),
            "description": meta.get("description"),
            "attribution": meta.get("attribution"),
            "limitations": meta.get("limitations", []),
            "compatible_model_count": len(model_names),
            "compatible_models": model_names,
            "training_capable": meta.get("training_capable", key in CARBON_DATASET_REGISTRY),
            **runtime_status,
        })

    return result


def _dataset_runtime_status(key: str, meta: dict) -> dict:
    """Return lightweight runtime availability metadata for dataset pickers."""
    if meta.get("ingestion_method") == "cloud_geotiff_ee":
        configured = bool(os.getenv(f"{key}_URL") or os.getenv(f"{key.upper()}_URL") or meta.get("raster_url"))
        return {
            "is_configured": configured,
            "requires_configuration": not configured,
            "availability_error": None if configured else f"Raster {key} belum dikonfigurasi.",
        }
    if meta.get("ingestion_method") == "mask_only":
        return {
            "is_configured": False,
            "requires_configuration": False,
            "availability_error": "Dataset ini hanya mask extent, bukan raster AGB/carbon yang dapat dianalisis.",
        }
    if key == "CHLORIS_AGB_STOCK" or meta.get("ingestion_method") == "chloris_downloads_index":
        from app.services.chloris_service import is_chloris_configured

        configured = is_chloris_configured()
        return {
            "is_configured": configured,
            "requires_configuration": not configured,
            "availability_error": None
            if configured
            else (
                "Isi CHLORIS_AGB_STOCK_URL atau CHLORIS_DATA_PATH, atau pastikan "
                "dependency pystac-client dan planetary-computer tersedia untuk "
                "fallback Planetary Computer. Alternatif: CHLORIS_ORGANIZATION_ID "
                "+ CHLORIS_REFRESH_TOKEN/CHLORIS_ID_TOKEN."
            ),
        }
    return {"is_configured": True, "requires_configuration": False, "availability_error": None}


def get_cached_external_dataset_health(key: str) -> dict:
    from app.core.config import get_settings

    cached = _DATASET_HEALTH_CACHE.get(key)
    if cached:
        ttl = max(60, int(getattr(get_settings(), "carbon_dataset_health_ttl_seconds", 900)))
        if time.time() - cached[0] > ttl:
            return {**cached[1], "status": "unknown", "stale": True}
        return cached[1]
    return {"key": key, "status": "unknown", "check_scope": "reachability_only", "error": None, "checked_at": None}


def check_external_dataset_health(key: str, refresh: bool = False) -> dict:
    result: dict[str, Any]
    """Check a public reference endpoint with a short, cached request."""
    from app.core.config import get_settings

    meta = CARBON_EXTERNAL_REGISTRY.get(key)
    if not meta:
        return {"key": key, "status": "unknown", "check_scope": "reachability_only", "error": "Dataset bukan external raster"}
    now = time.time()
    ttl = max(60, int(getattr(get_settings(), "carbon_dataset_health_ttl_seconds", 900)))
    cached = _DATASET_HEALTH_CACHE.get(key)
    if cached and not refresh and now - cached[0] <= ttl:
        return cached[1]

    url = meta.get("service_url")
    if meta.get("global_url_template"):
        years = meta.get("available_years") or [meta.get("year", 2025)]
        url = meta["global_url_template"].format(year=max(years))
    elif meta.get("tile_url_template"):
        template = meta["tile_url_template"]
        if "{tile_id}" in template:
            url = template.format(tile_id="N00E100", year=max(meta.get("available_years") or [meta.get("year", 2020)]))
        else:
            url = template.format(lat_tile="00N", lon_tile="100E")
    if not url:
        result = {"key": key, "status": "unknown", "check_scope": "reachability_only", "error": "Tidak ada URL health check"}
        _DATASET_HEALTH_CACHE[key] = (now, result)
        return result

    started = time.perf_counter()
    try:
        response = public_http.head(url, timeout=5)
        if response.status_code in {405, 501}:
            response.close()
            response = public_http.get(url, headers={"Range": "bytes=0-1023"}, timeout=5, max_bytes=1024)
        try:
            ok = 200 <= response.status_code < 400
            result = {
                "key": key,
                "check_scope": "reachability_only",
                "status": "healthy" if ok else "unavailable",
                "http_status": response.status_code,
                "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                "checked_at": datetime.now(UTC).isoformat(),
                "error": None if ok else f"HTTP {response.status_code}",
            }
        finally:
            response.close()
    except (requests.RequestException, ValueError):
        result = {
            "key": key,
            "check_scope": "reachability_only",
            "status": "unavailable",
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "checked_at": datetime.now(UTC).isoformat(),
            "error": "Health check request failed",
        }
    _DATASET_HEALTH_CACHE[key] = (now, result)
    return result


def _aoi_bbox_and_geometry(aoi: dict) -> tuple[tuple[float, float, float, float], dict | None]:
    """Return a WGS84 bbox and optional GeoJSON geometry for local rasters."""
    if aoi.get("geojson"):
        payload = aoi["geojson"]
        if payload.get("type") == "Feature":
            geometry = payload.get("geometry")
        elif payload.get("type") == "FeatureCollection":
            geometry = {
                "type": "GeometryCollection",
                "geometries": [feature["geometry"] for feature in payload.get("features", [])],
            }
        else:
            geometry = payload
        if not geometry:
            raise AnalysisError("AOI GeoJSON tidak memiliki geometry.", 400)

        coordinates: list[float] = []

        def collect(value):
            if isinstance(value, dict):
                if "coordinates" in value:
                    collect(value["coordinates"])
                if "geometries" in value:
                    collect(value["geometries"])
                return
            if isinstance(value, (list, tuple)):
                if len(value) >= 2 and all(isinstance(v, (int, float)) for v in value[:2]):
                    coordinates.extend([float(value[0]), float(value[1])])
                    return
                for child in value:
                    collect(child)

        collect(geometry.get("coordinates"))
        if len(coordinates) < 4:
            raise AnalysisError("AOI GeoJSON coordinates tidak valid.", 400)
        lons = coordinates[0::2]
        lats = coordinates[1::2]
        return (min(lons), min(lats), max(lons), max(lats)), geometry

    return (
        float(aoi["west"]), float(aoi["south"]),
        float(aoi["east"]), float(aoi["north"]),
    ), None


def _local_aoi_areas_ha(data: dict, bbox: tuple[float, float, float, float], geometry: dict | None) -> tuple[float, float, float]:
    """Compute AOI areas locally so COG-only analysis does not call EE getInfo()."""
    from pyproj import Geod
    from shapely.geometry import box, shape

    geod = Geod(ellps="WGS84")
    original_geometry = shape(geometry) if geometry is not None else box(*bbox)
    original_area = abs(geod.geometry_area_perimeter(original_geometry)[0]) / 10000.0
    bbox_area = abs(geod.geometry_area_perimeter(box(*bbox))[0]) / 10000.0
    calculation_area = original_area if data.get("clip_to_aoi", True) and geometry is not None else bbox_area
    return original_area, original_area, calculation_area


def _reference_load_only_response(
    *,
    dataset_info: dict,
    dataset_year: int,
    reference_tile_url: str | None,
    ref_vis_params: dict,
    calculation_mode: str = "load_only",
    algorithm: str = "direct_raster",
    scale: float | int | None = None,
    provider_type: str = "external_raster",
    description: str | None = None,
) -> dict:
    """Return a cheap layer response without raster statistics or AOI area calls.

    ``load_only`` is deliberately a separate response mode. A map tile still
    gets returned when the provider supports one, but no reduceRegion, raster
    window read, geometry area, or model inference is performed. This keeps an
    AOI useful for clipping while avoiding the operations that commonly hit
    Earth Engine memory and request-time limits.
    """
    unit = dataset_info.get("unit", "Mg C/ha")
    reference_resolution = dataset_info.get("resolution")
    value_kind = _carbon_dataset_value_kind(dataset_info)
    layer = {
        "tile_url": reference_tile_url,
        "statistics": None,
        "unit": unit,
        "vis_params": ref_vis_params,
        "inference_mode": "reference_only_load_only",
    }
    ref = {
        "tile_url": reference_tile_url,
        "name": dataset_info.get("name"),
        "full_name": dataset_info.get("full_name"),
        "year": dataset_info.get("year"),
        "resolution": dataset_info.get("resolution"),
        "unit": unit,
        "target_pool": dataset_info.get("target_pool"),
        "gee_id": dataset_info.get("gee_id"),
        "service_url": dataset_info.get("service_url"),
        "provider_type": dataset_info.get("provider_type", provider_type),
        "is_temporal": dataset_info.get("is_temporal", False),
        "requested_year": dataset_info.get("requested_year", dataset_year),
        "description": dataset_info.get("description"),
        "vis_params": ref_vis_params,
        "statistics": None,
        "load_info": {"mode": "load_only", "statistics_available": False},
    }
    if dataset_info.get("key") == "CHLORIS_AGB_STOCK":
        ref["source"] = dataset_info.get("source")
        ref["load_note"] = _chloris_source_note(dataset_info.get("source"))
    return {
        "carbon_estimated": layer,
        "carbon_reference": ref,
        "area_info": {
            "calculation_mode": calculation_mode,
            "original_aoi_area_ha": None,
            "filtering_area_ha": None,
            "calculation_area_ha": None,
            "total_carbon_tons": None,
            "carbon_dioxide_equivalent_tons": None,
            "description": description or (
                "Mode load-only: layer referensi dimuat tanpa statistik, luas AOI, "
                "atau estimasi model."
            ),
        },
        "model_info": {
            "model_name": "reference_only",
            "algorithm": algorithm,
            "calculation_mode": calculation_mode,
            "display_mode": "reference_only",
            "load_only": True,
            "scale": scale if scale is not None else dataset_info.get("resolution"),
            "summary_scale_m": None,
            "map_resolution_m": reference_resolution,
            "map_resolution_mode": "reference",
            "reference_support_m": reference_resolution,
            "data_value_kind": value_kind,
            "reference_dataset": dataset_info.get("key"),
            "reference_dataset_year": dataset_info.get("year", dataset_year),
            "target_pool": dataset_info.get("target_pool"),
            "analysis_year": dataset_info.get("year", dataset_year),
        },
        "data_quality": {
            "valid_pixel_pct": None,
            "gap_filled": None,
            "images_used": None,
            "coefficient_of_variation_pct": None,
            "model_r2": None,
            "model_rmse": None,
        },
    }


def _carbon_dataset_value_kind(dataset_info: dict) -> str:
    """Classify the source product without calling satellite estimates field measurements."""
    explicit = dataset_info.get("data_value_kind")
    if isinstance(explicit, str) and explicit in {"measured", "imputed", "modeled", "derived"}:
        return explicit
    if explicit == "field_measurement":
        return "measured"
    if dataset_info.get("key") == "GEDI_L4D":
        return "imputed"
    if dataset_info.get("transform") == "tropical_detritus_proxy":
        return "derived"
    if dataset_info.get("transform") in {"density_depth_integration", "soil_stock_integration"}:
        return "derived"
    return "modeled"


def _analyze_local_reference_only(
    data: dict,
    dataset_info: dict,
    dataset_meta: dict,
    dataset_year: int,
    roi_original,
    roi_for_calculation,
    roi_for_filtering,
    calculation_mode: str,
    vis_min: int,
    vis_max: int,
    vis_palette: list[str],
    db: Session,
    load_only: bool = False,
) -> dict:
    """Calculate reference-only statistics from a tiled/global COG without GEE."""
    import numpy as np
    from rasterio.features import geometry_mask
    from rasterio.warp import transform_geom
    from app.providers.local_raster_provider import GridSpec, load_carbon_reference_to_grid

    bbox, geometry = _aoi_bbox_and_geometry(data["aoi"])
    resolution = float(dataset_meta.get("resolution") or 100)
    ref_vis_params = {
        "min": dataset_info.get("vis_min", vis_min),
        "max": dataset_info.get("vis_max", vis_max),
        "palette": dataset_info.get("vis_palette", vis_palette),
    }
    label_year = dataset_info.get("year", dataset_year)
    tile_base = (
        "/api/carbon/chloris/reference-tiles" if dataset_info["key"] == "CHLORIS_AGB_STOCK"
        else f"/api/carbon/reference-tiles/{dataset_info['key']}"
    )
    reference_tile_url = (
        f"{tile_base}/{{z}}/{{x}}/{{y}}.png"
        f"?year={label_year}&min={ref_vis_params['min']}&max={ref_vis_params['max']}"
    )
    if load_only:
        return _reference_load_only_response(
            dataset_info=dataset_info,
            dataset_year=dataset_year,
            reference_tile_url=reference_tile_url,
            ref_vis_params=ref_vis_params,
            calculation_mode="load_only",
            algorithm="direct_cog_raster",
            scale=resolution,
            provider_type=dataset_info.get("provider_type", "external_raster"),
            description=(
                "Mode load-only: tile COG referensi tersedia; statistik raster dan "
                "luas AOI belum dihitung."
            ),
        )
    grid = GridSpec(bbox, resolution_m=resolution)
    labels, load_info = load_carbon_reference_to_grid(dataset_info["key"], grid, year=dataset_year)

    valid = np.isfinite(labels)
    if geometry is not None:
        geometry_projected = transform_geom("EPSG:4326", grid.crs, geometry)
        inside = geometry_mask([geometry_projected], out_shape=grid.shape, transform=grid.transform, invert=True)
        valid &= inside
    values = labels[valid]
    if values.size == 0:
        raise AnalysisError(
            f"Dataset '{dataset_info['key']}' tidak memiliki nilai valid pada AOI.",
            422,
            extra={"dataset": dataset_info["key"]},
        )

    mean_carbon = float(np.mean(values))
    std_carbon = float(np.std(values))
    min_carbon = float(np.min(values))
    max_carbon = float(np.max(values))
    original_area, filtering_area, calculation_area = _local_aoi_areas_ha(data, bbox, geometry)
    if dataset_info["key"] == "CHLORIS_AGB_STOCK":
        # A licensed reporting unit can cover only part of the requested AOI.
        # Never extrapolate its biomass density across uncovered/nodata pixels.
        pixel_area_ha = abs(grid.transform.a * grid.transform.e) / 10_000
        calculation_area = min(calculation_area, float(values.size) * pixel_area_ha)
        load_info["valid_pixel_count"] = int(values.size)
        load_info["covered_area_ha"] = calculation_area
    total_carbon_tons = mean_carbon * calculation_area
    co2_factor = config_service.get_analysis_defaults(db)["carbon_co2_factor"]
    stats_out = {
        "mean": round(mean_carbon, 2),
        "std_dev": round(std_carbon, 2),
        "min": round(min_carbon, 2),
        "max": round(max_carbon, 2),
    }
    label_year = load_info.get("label_year", dataset_info.get("year"))
    return {
        "carbon_estimated": {
            "tile_url": reference_tile_url,
            "statistics": stats_out,
            "unit": dataset_info.get("unit", "Mg C/ha"),
            "vis_params": ref_vis_params,
            "inference_mode": "reference_only",
        },
        "carbon_reference": {
            "tile_url": reference_tile_url,
            "name": dataset_info["name"],
            "full_name": dataset_info["full_name"],
            "year": label_year,
            "resolution": dataset_info.get("resolution"),
            "unit": dataset_info.get("unit", "Mg C/ha"),
            "target_pool": dataset_info.get("target_pool"),
            "gee_id": None,
            "service_url": dataset_info.get("service_url"),
            "provider_type": dataset_info.get("provider_type", "external_raster"),
            "is_temporal": dataset_info.get("is_temporal", False),
            "requested_year": dataset_info.get("requested_year"),
            "description": dataset_info["description"],
            "vis_params": ref_vis_params,
            "statistics": stats_out,
            "load_info": load_info,
        },
        "area_info": {
            "calculation_mode": calculation_mode,
            "original_aoi_area_ha": round(original_area, 2),
            "filtering_area_ha": round(filtering_area, 2),
            "calculation_area_ha": round(calculation_area, 2),
            "total_carbon_tons": round(total_carbon_tons, 2),
            "carbon_dioxide_equivalent_tons": round(total_carbon_tons * co2_factor, 2),
            "description": "Mode reference-only: statistik dihitung langsung dari COG referensi lokal, tanpa model estimasi SAVEGEO.",
        },
        "model_info": {
            "model_name": "reference_only",
            "algorithm": "direct_cog_raster",
            "calculation_mode": calculation_mode,
            "display_mode": "reference_only",
            "scale": resolution,
            "summary_scale_m": resolution,
            "map_resolution_m": resolution,
            "map_resolution_mode": "reference",
            "reference_support_m": dataset_info.get("resolution") or resolution,
            "data_value_kind": _carbon_dataset_value_kind(dataset_info),
            "reference_dataset": dataset_info["key"],
            "reference_dataset_year": load_info.get("label_year", dataset_info.get("year")),
            "target_pool": dataset_info.get("target_pool"),
            # Reference-only mode has no Sentinel-2 inference year. Report the
            # selected raster vintage so the result cannot be mistaken for a
            # model prediction from the current imagery year.
            "analysis_year": label_year,
        },
    }


def _analyze_external_reference_only(
    data: dict,
    dataset_info: dict,
    dataset_meta: dict,
    dataset_year: int,
    db: Session,
) -> dict:
    """Analyze REST-backed references without constructing an EE geometry.

    SoilGrids returns SOC concentration and bulk density. We expose the SOC
    statistics and derive a 0-30 cm stock estimate in Mg C/ha from both layers.
    """
    if bool(data.get("load_only")):
        vis_params = {
            "min": dataset_info.get("vis_min", 0),
            "max": dataset_info.get("vis_max", 80),
            "palette": dataset_info.get("vis_palette", []),
        }
        return _reference_load_only_response(
            dataset_info=dataset_info,
            dataset_year=dataset_year,
            reference_tile_url=None,
            ref_vis_params=vis_params,
            calculation_mode="load_only",
            algorithm="soilgrids_rest",
            scale=dataset_info.get("resolution"),
            provider_type=dataset_info.get("provider_type", "external_raster"),
            description=(
                "Mode load-only: SoilGrids REST tidak menyediakan tile; statistik "
                "sampling dapat diminta setelah AOI dan mode hitung diaktifkan."
            ),
        )

    from app.providers.external_carbon_provider import _geojson_to_bbox

    aoi = data["aoi"]
    aoi_geojson = aoi.get("geojson")
    if aoi_geojson:
        bbox = _geojson_to_bbox(aoi_geojson)
    else:
        bbox = (float(aoi["west"]), float(aoi["south"]), float(aoi["east"]), float(aoi["north"]))
        aoi_geojson = {
            "type": "Polygon",
            "coordinates": [[
                [bbox[0], bbox[1]], [bbox[2], bbox[1]],
                [bbox[2], bbox[3]], [bbox[0], bbox[3]], [bbox[0], bbox[1]],
            ]],
        }

    stats = ExternalRasterProvider().get_stats_for_aoi(dataset_meta, aoi_geojson)
    from pyproj import Geod
    from shapely.geometry import box, shape
    from shapely.ops import unary_union

    geod = Geod(ellps="WGS84")
    geometry_payload = aoi_geojson
    if aoi_geojson.get("type") == "Feature":
        geometry_payload = aoi_geojson.get("geometry") or {}
    elif aoi_geojson.get("type") == "FeatureCollection":
        geometry_payload = None
        geometries = [feature.get("geometry") for feature in aoi_geojson.get("features", []) if feature.get("geometry")]
        if geometries:
            geometry = unary_union([shape(item) for item in geometries])
        else:
            geometry = box(*bbox)
    if geometry_payload is not None:
        geometry = shape(geometry_payload)
    area_ha = abs(geod.geometry_area_perimeter(geometry)[0]) / 10000.0
    if not data.get("clip_to_aoi", True):
        area_ha = abs(geod.geometry_area_perimeter(box(*bbox))[0]) / 10000.0
    stats_out = {key: stats.get(key) for key in ("mean", "std_dev", "min", "max")}
    stock_mean = stats.get("stock_mean")
    total_carbon_tons = stock_mean * area_ha if stock_mean is not None else None
    co2_factor = config_service.get_analysis_defaults(db)["carbon_co2_factor"]
    vis_params = {
        "min": dataset_info.get("vis_min", 0),
        "max": dataset_info.get("vis_max", 80),
        "palette": dataset_info.get("vis_palette", []),
    }
    return {
        "carbon_estimated": {
            "tile_url": None,
            "statistics": stats_out,
            "unit": dataset_info.get("unit", stats.get("unit", "")),
            "vis_params": vis_params,
            "inference_mode": "reference_only",
        },
        "carbon_reference": {
            "tile_url": None,
            "name": dataset_info["name"],
            "full_name": dataset_info["full_name"],
            "year": dataset_info.get("year"),
            "resolution": dataset_info.get("resolution"),
            "unit": dataset_info.get("unit", stats.get("unit", "")),
            "target_pool": dataset_info.get("target_pool"),
            "gee_id": None,
            "service_url": dataset_info.get("service_url"),
            "provider_type": dataset_info.get("provider_type", "external_raster"),
            "is_temporal": dataset_info.get("is_temporal", False),
            "requested_year": dataset_year,
            "description": dataset_info["description"],
            "vis_params": vis_params,
            "statistics": stats_out,
            "load_info": {
                "method": "soilgrids_rest",
                "n_samples": stats.get("n_samples"),
                "derived_stock_mean_mg_c_ha": stock_mean,
                "derived_stock_n_samples": stats.get("stock_n_samples"),
                "rock_fragment_correction_applied": stats.get("rock_fragment_correction_applied", False),
                "rock_fragment_mean_pct": stats.get("rock_fragment_mean_pct"),
                "rock_fragment_n_samples": stats.get("rock_fragment_n_samples", 0),
            },
        },
        "area_info": {
            "calculation_mode": "clipped_aoi" if data.get("clip_to_aoi", True) else "full_tiles",
            "original_aoi_area_ha": round(area_ha, 2),
            "filtering_area_ha": round(area_ha, 2),
            "calculation_area_ha": round(area_ha, 2),
            "total_carbon_tons": round(total_carbon_tons, 2) if total_carbon_tons is not None else None,
            "carbon_dioxide_equivalent_tons": round(total_carbon_tons * co2_factor, 2) if total_carbon_tons is not None else None,
            "description": "SoilGrids menampilkan SOC (g/kg) dan stok 0-30 cm turunan dari SOC, bulk density bdod, serta koreksi coarse/rock fragments cfvo per lapisan.",
        },
        "model_info": {
            "model_name": "reference_only",
            "algorithm": "soilgrids_rest",
            "calculation_mode": "reference_only",
            "display_mode": "reference_only",
            "scale": dataset_info.get("resolution"),
            "summary_scale_m": dataset_info.get("resolution"),
            "map_resolution_m": dataset_info.get("resolution"),
            "map_resolution_mode": "reference",
            "reference_support_m": dataset_info.get("resolution"),
            "data_value_kind": _carbon_dataset_value_kind(dataset_info),
            "reference_dataset": dataset_info["key"],
            "reference_dataset_year": dataset_year,
            "target_pool": dataset_info.get("target_pool"),
            # SoilGrids is a static 2017 product; the Sentinel-2 year is not
            # used by this direct reference calculation.
            "analysis_year": dataset_year,
        },
        "data_quality": {
            "valid_pixel_pct": None,
            "gap_filled": None,
            "images_used": stats.get("n_samples"),
            "coefficient_of_variation_pct": round((stats["std_dev"] / stats["mean"]) * 100, 1) if stats.get("mean") else None,
            "model_r2": None,
            "model_rmse": None,
        },
    }


# ─────────────────────────────────────────────
# GEE-heavy analysis helpers / route-body logic
# ─────────────────────────────────────────────

def calculate_carbon_summary_for_year(
    db, inference_engine, roi, year, start_month, end_month, cloud_threshold, carbon_scale,
    include_tile: bool = False, vis_params: dict | None = None,
):
    analysis_defaults = config_service.get_analysis_defaults(db)
    meta = inference_engine.model.metadata
    gee_algo_type = meta.get("gee_algorithm_type") or (
        "native_classifier" if meta.get("gee_classifier_path")
        else ("linear_expression" if meta.get("gee_deployable") else "server_side_only")
    )

    area_ha = geometry_area_ha(roi)
    co2_factor = analysis_defaults["carbon_co2_factor"]
    tile_url = None

    if gee_algo_type in ("linear_expression", "native_classifier"):
        carbon_image = inference_engine.predict_for_region(
            roi=roi, year=year,
            start_month=start_month, end_month=end_month,
            cloud_threshold=cloud_threshold,
        ).clip(roi)
        stats = carbon_image.reduceRegion(
            reducer=ee.Reducer.mean()
                .combine(ee.Reducer.stdDev(), "", True)
                .combine(ee.Reducer.min(), "", True)
                .combine(ee.Reducer.max(), "", True),
            geometry=roi,
            scale=carbon_scale,
            maxPixels=config_service.get_analysis_defaults(db)["max_pixels"],
            bestEffort=True,
            tileScale=8,
        ).getInfo()
        mean_carbon = stats.get("carbon_estimated_mean", 0) or 0
        std_dev = stats.get("carbon_estimated_stdDev", 0) or 0
        min_carbon = stats.get("carbon_estimated_min", 0) or 0
        max_carbon = stats.get("carbon_estimated_max", 0) or 0

        # Timelapse playback needs a tile per year, not just scalars - only
        # generated on request (include_tile) since getMapId has real latency
        # and a chart-only caller (analyze_carbon_delta's default) doesn't need it.
        if include_tile:
            _vis = vis_params or {
                "min": analysis_defaults["carbon_vis_min"],
                "max": analysis_defaults["carbon_vis_max"],
                "palette": analysis_defaults["carbon_vis_palette"],
            }
            try:
                map_id = carbon_image.visualize(**_gee_visualize_params(_vis)).getMapId()
                tile_url = map_id["tile_fetcher"].url_format
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Timelapse tile generation failed for year {year}: {e}")
    else:
        sampled = inference_engine.predict_for_region_sampled(
            roi=roi, year=year,
            start_month=start_month, end_month=end_month,
            cloud_threshold=cloud_threshold,
            scale=carbon_scale,
        )
        mean_carbon = sampled["mean"]
        std_dev = sampled["std"]
        min_carbon = sampled["min"]
        max_carbon = sampled["max"]
        # No raster to tile for sampled/server-side-only models (point predictions only).

    total_carbon = mean_carbon * area_ha
    quality = inference_engine.inference_quality
    return {
        "year": int(year),
        "mean_density": round(mean_carbon, 2),
        "std_dev": round(std_dev, 2),
        "min": round(min_carbon, 2),
        "max": round(max_carbon, 2),
        "area_ha": round(area_ha, 2),
        "total_carbon_tons": round(total_carbon, 2),
        "carbon_dioxide_equivalent_tons": round(total_carbon * co2_factor, 2),
        "tile_url": tile_url,
        # Per-year data quality (P0) - lets a year-over-year swing be checked
        # against composite quality instead of assumed to be real biomass
        # change. `images_used` reset per-call in both inference paths (see
        # CarbonInferenceEngine) so this is this year's own count, not a
        # cross-year cumulative total.
        "images_used": quality.images_used,
        "valid_pixel_pct": quality.valid_pixel_pct,
        "gap_filled": quality.gap_filled,
        "source_provenance": list(quality.provider_scenes),
    }


def analyze_carbon(db: Session, data: dict) -> dict:
    if data.get("extension") == "green_rankings":
        from app.services.green_rankings import run_batch

        return run_batch(data)
    if data.get("extension"):
        from app.services.carbon_extensions import analyze_extension

        return analyze_extension(data)
    if data.get("reference_dataset") in {"TROPICAL_LITTER_REFERENCE", "TROPICAL_DEADWOOD_REFERENCE"} and not data.get("model_name") and not data.get("reference_only") and not data.get("load_only"):
        from app.services.detritus_training import ensure_model

        if not data.get("aoi"):
            raise AnalysisError("AOI diperlukan untuk estimasi serasah/kayu mati.", 422)
        pool = "litter" if "LITTER" in data["reference_dataset"] else "deadwood"
        model = ensure_model(db, pool)
        if model.get("lifecycle_state") == "active":
            data = {**data, "model_name": model["name"]}
        else:
            # A trained proxy model remains quarantined until independent
            # review. Return the selected reference baseline instead of trying
            # to load its JSON ensemble through the generic ONNX path.
            data = {**data, "model_name": None, "reference_only": True}
    if data.get("simple_mode") and data.get("reference_only") and data.get("reference_dataset") in {"SPAWN", "ORNL_BGB", "SOILGRIDS_OCS_0_30CM"}:
        from app.services.carbon_pool_service import analyze_carbon_pool

        return analyze_carbon_pool(db, data)
    if data.get("model_name") == GRANITE_BIOMASS_MODEL_NAME:
        raise AnalysisError("Model IBM Granite menggunakan jalur HLS khusus. Jalankan melalui estimasi karbon lokal.", 422)

    if "aoi" not in data:
        raise AnalysisError("Missing required field: aoi", 400)

    reference_key = str(data.get("reference_dataset") or "")
    pool_meta = (
        CARBON_DATASET_REGISTRY.get(reference_key)
        or CARBON_EXTERNAL_REGISTRY.get(reference_key)
        or CARBON_ARCGIS_REGISTRY.get(reference_key)
        or {}
    )
    builtin = get_builtin_carbon_model(data.get("model_name"), db=db)
    pool_reference_request = pool_meta.get("pool_analysis") and (
        data.get("reference_only") or data.get("load_only") or not data.get("model_name")
    )
    if reference_key == "CHLORIS_AGB_STOCK" and pool_reference_request:
        # Chloris reference-only map/statistics use the local COG path and do
        # not require Earth Engine credentials. Model inference still uses
        # the AOI pool-analysis route when a compatible model is selected.
        pool_reference_request = False
    if (builtin and not data.get("reference_only") and not data.get("load_only")) or pool_reference_request:
        if not pool_meta.get("pool_analysis") and not (builtin and (builtin["metadata_json"].get("method") == "saved_reference_ensemble" or (data.get("reference_dataset") == "SPAWN" and builtin["metadata_json"].get("training_mode") == "reference_raster"))):
            raise AnalysisError("Model BGB/SOC tidak kompatibel dengan dataset yang dipilih.", 422)
        from app.services.carbon_pool_service import analyze_carbon_pool

        return analyze_carbon_pool(db, data)

    year = int(data.get("year", datetime.now(UTC).year))
    start_month = int(data.get("start_month", 1))
    end_month = int(data.get("end_month", 12))
    cloud_threshold = int(data.get("cloud_threshold", config_service.get_analysis_defaults(db)["cloud_threshold"]))
    clip_to_aoi = data.get("clip_to_aoi", True)
    load_only = bool(data.get("load_only"))
    model_name = data.get("model_name")
    dataset_year = int(data.get("dataset_year", 2010))
    reference_dataset = data.get("reference_dataset", "WCMC")
    reference_only = bool(data.get("reference_only")) or (
        not model_name
        and (
                reference_dataset == "CHLORIS_AGB_STOCK"
                or (
                    reference_dataset in CARBON_EXTERNAL_REGISTRY
                    and (get_external_carbon_meta(reference_dataset) or {}).get("ingestion_method") == "cog_rasterio"
                )
                or (
                    reference_dataset in CARBON_EXTERNAL_REGISTRY
                    and (get_external_carbon_meta(reference_dataset) or {}).get("ingestion_method") == "soilgrids_rest"
                )
                or reference_dataset in CARBON_DATASET_REGISTRY
        )
    )
    # A load-only request is explicitly a layer operation. Even if an old
    # client accidentally includes model_name, never enter model inference.
    if load_only:
        reference_only = True
    analysis_defaults = config_service.get_analysis_defaults(db)
    vis_min = int(data.get("vis_min", analysis_defaults["carbon_vis_min"]))
    vis_max = int(data.get("vis_max", analysis_defaults["carbon_vis_max"]))
    vis_palette = data.get("vis_palette", analysis_defaults["carbon_vis_palette"])
    carbon_scale = int(data.get("scale", analysis_defaults["carbon_scale"]))
    visualization_mode = str(data.get("auto_vis_mode") or "p2_98").lower()
    if visualization_mode not in {"admin", "p2_98", "p5_95", "min_max"}:
        visualization_mode = "p2_98"
    auto_vis = bool(data.get("auto_vis", False)) and visualization_mode != "admin"
    match_reference_vis = bool(data.get("match_reference_vis", True))
    cloud_mask_technique = resolve_cloud_mask_technique(data.get("cloud_mask_technique"))

    # Audit: "S2 SR vs TOA provenance for 2015" - carbon inference always
    # composites Sentinel-2 via COPERNICUS/S2_SR_HARMONIZED (see
    # CarbonInferenceEngine._safe_s2_composite), whose real global L2A data
    # starts 2017-03-28, not the satellite's 2015 launch date - verified
    # live: requesting 2015/2016 returns zero images for every AOI tried.
    # 2015/2016 used to pass this check and fail confusingly deep inside GEE
    # processing instead; reject upfront with a clear reason.
    year_min, year_max = 2017, datetime.now(UTC).year
    if not reference_only and not (year_min <= year <= year_max):
        raise AnalysisError(
            f"Year harus antara {year_min}-{year_max} (Sentinel-2 Surface Reflectance belum tersedia sebelum {year_min})",
            400,
        )

    dataset_info = get_dataset_meta(reference_dataset, dataset_year)

    if reference_only and reference_dataset == "CHLORIS_AGB_STOCK":
        from app.services.chloris_service import ChlorisUnavailableError, resolve_chloris_download

        if dataset_year not in dataset_info.get("available_years", []):
            try:
                resolve_chloris_download(year=dataset_year)
            except ChlorisUnavailableError as exc:
                raise AnalysisError(str(exc), 422) from exc
        if load_only:
            layer = get_direct_carbon_reference_layer(reference_dataset, dataset_year, vis_min, vis_max)
            return _reference_load_only_response(
                dataset_info={**dataset_info, "source": layer.get("source")},
                dataset_year=dataset_year,
                reference_tile_url=layer["tile_url"],
                ref_vis_params=layer["vis_params"],
                scale=layer["resolution"],
                description=layer.get("load_note"),
            )
        if dataset_year in dataset_info.get("licensed_available_years", []):
            try:
                return _analyze_local_reference_only(
                    data, dataset_info, dataset_info, dataset_year, None, None, None,
                    "clipped_aoi" if clip_to_aoi else "full_tiles",
                    vis_min, vis_max, vis_palette, db,
                )
            except ChlorisUnavailableError as exc:
                raise AnalysisError(str(exc), 422) from exc

    # SoilGrids is a REST reference and must remain usable when Earth Engine
    # credentials are unavailable. Handle it before constructing any ee.Geometry.
    if (
        reference_only
        and reference_dataset in CARBON_EXTERNAL_REGISTRY
        and CARBON_EXTERNAL_REGISTRY[reference_dataset].get("ingestion_method") == "soilgrids_rest"
    ):
        return _analyze_external_reference_only(data, dataset_info, CARBON_EXTERNAL_REGISTRY[reference_dataset], dataset_year, db)

    _is_arcgis_ref = is_arcgis_carbon_dataset(reference_dataset)
    _arcgis_ref_meta = get_arcgis_carbon_meta(reference_dataset) if _is_arcgis_ref else None
    _is_external_ref = is_external_carbon_dataset(reference_dataset)
    _external_ref_meta = get_external_carbon_meta(reference_dataset) if _is_external_ref else None

    if reference_only and load_only and _is_arcgis_ref and _arcgis_ref_meta:
        ref_vis_params = {
            "min": _arcgis_ref_meta.get("vis_min", vis_min),
            "max": _arcgis_ref_meta.get("vis_max", vis_max),
            "palette": _arcgis_ref_meta.get("vis_palette", vis_palette),
        }
        return _reference_load_only_response(
            dataset_info=dataset_info,
            dataset_year=dataset_year,
            reference_tile_url=f"/api/arcgis/tiles/{reference_dataset}/{{z}}/{{y}}/{{x}}",
            ref_vis_params=ref_vis_params,
            calculation_mode="load_only",
            algorithm="arcgis_tile",
            scale=_arcgis_ref_meta.get("resolution"),
            provider_type=_arcgis_ref_meta.get("provider_type", "arcgis"),
            description=(
                "Mode load-only: tile ArcGIS dimuat tanpa histogram, luas AOI, "
                "atau estimasi model."
            ),
        )

    if (
        reference_only
        and load_only
        and _is_external_ref
        and _external_ref_meta is not None
        and _external_ref_meta.get("ingestion_method") == "cog_rasterio"
    ):
        # COG load-only needs only the provider tile URL. Avoid creating an EE
        # geometry so this path remains usable when EE credentials are absent.
        return _analyze_local_reference_only(
            data=data,
            dataset_info=dataset_info,
            dataset_meta=_external_ref_meta,
            dataset_year=dataset_year,
            roi_original=None,
            roi_for_calculation=None,
            roi_for_filtering=None,
            calculation_mode="load_only",
            vis_min=vis_min,
            vis_max=vis_max,
            vis_palette=vis_palette,
            db=db,
            load_only=True,
        )

    # A COG reference-only calculation obtains its AOI statistics locally.
    # Keep it ahead of `geojson_to_ee_geometry()` so this documented fallback
    # remains operational when the Earth Engine client is unavailable or busy.
    # The local reader derives its own bbox/geometry from the GeoJSON payload;
    # none of the EE geometry values below are needed on this branch.
    if (
        reference_only
        and _is_external_ref
        and _external_ref_meta is not None
        and _external_ref_meta.get("ingestion_method") == "cog_rasterio"
    ):
        return _analyze_local_reference_only(
            data=data,
            dataset_info=dataset_info,
            dataset_meta=_external_ref_meta,
            dataset_year=dataset_year,
            roi_original=None,
            roi_for_calculation=None,
            roi_for_filtering=None,
            calculation_mode="clipped_aoi" if clip_to_aoi else "full_tiles",
            vis_min=vis_min,
            vis_max=vis_max,
            vis_palette=vis_palette,
            db=db,
            load_only=load_only,
        )

    if "geojson" in data["aoi"]:
        roi_original = geojson_to_ee_geometry(data["aoi"]["geojson"])
        has_geojson = True
    else:
        roi_original = ee.Geometry.Rectangle([
            data["aoi"]["west"], data["aoi"]["south"],
            data["aoi"]["east"], data["aoi"]["north"]
        ])
        has_geojson = False

    if clip_to_aoi and has_geojson:
        roi_for_calculation = roi_original
    else:
        # Keep the bounds server-side. The previous bounds().getInfo() call
        # forced a synchronous geometry round trip before every analysis and
        # became a timeout hotspot for complex FeatureCollections.
        roi_for_calculation = roi_original.bounds(maxError=1)
    calculation_mode = "clipped_aoi" if (clip_to_aoi and has_geojson) else "full_tiles"

    _is_cloud_geotiff_ee_ref = (
        _is_external_ref
        and _external_ref_meta is not None
        and _external_ref_meta.get("ingestion_method") in {"cloud_geotiff_ee", "chloris_downloads_index"}
    )
    if not _is_arcgis_ref and not _is_external_ref:
        carbon_reference = load_carbon_reference_ee(reference_dataset, dataset_year=dataset_year, roi=roi_for_calculation)
    elif _is_cloud_geotiff_ee_ref:
        try:
            carbon_reference = load_external_carbon_reference_ee(
                reference_dataset, dataset_year, roi_for_calculation
            )
        except ValueError as _ext_ee_err:
            raise AnalysisError(str(_ext_ee_err), 422, extra={"dataset": reference_dataset})
    else:
        carbon_reference = None

    if reference_only:
        if carbon_reference is None:
            raise AnalysisError(
                f"Dataset '{reference_dataset}' belum mendukung mode reference-only.",
                422,
                extra={"dataset": reference_dataset},
            )

        ref_vis_params = {
            "min": dataset_info.get("vis_min", vis_min),
            "max": dataset_info.get("vis_max", vis_max),
            "palette": dataset_info.get("vis_palette", vis_palette),
        }
        reference_display = carbon_reference.clip(roi_for_calculation)
        reference_tile_url = None
        try:
            reference_tile_url = (
                reference_display.visualize(**_gee_visualize_params(ref_vis_params))
                .getMapId()["tile_fetcher"].url_format
            )
        except Exception as ref_tile_err:  # noqa: BLE001
            logger.warning(f"Reference-only tile failed for '{reference_dataset}': {ref_tile_err}")

        if load_only:
            return _reference_load_only_response(
                dataset_info=dataset_info,
                dataset_year=dataset_year,
                reference_tile_url=reference_tile_url,
                ref_vis_params=ref_vis_params,
                calculation_mode="load_only",
                algorithm="direct_raster",
                scale=dataset_info.get("resolution") or carbon_scale,
                provider_type=dataset_info.get("provider_type", "gee"),
            )

        reference_resolution = int(float(dataset_info.get("resolution") or carbon_scale))
        reference_scale = max(carbon_scale, reference_resolution)
        try:
            reference_stats_raw = reference_display.reduceRegion(
                reducer=ee.Reducer.mean()
                    .combine(ee.Reducer.stdDev(), "", True)
                    .combine(ee.Reducer.min(), "", True)
                    .combine(ee.Reducer.max(), "", True),
                geometry=roi_for_calculation,
                scale=reference_scale,
                maxPixels=config_service.get_analysis_defaults(db)["max_pixels"],
                bestEffort=True,
                tileScale=8,
            ).getInfo()
        except Exception as ref_stats_err:  # noqa: BLE001
            logger.warning(f"Reference-only stats failed for '{reference_dataset}': {ref_stats_err}")
            reference_stats_raw = {}

        # Reuse identical geometries so a reference-only request makes at
        # most one EE area round trip (two only when a complex GeoJSON is
        # intentionally expanded to its bounding box).
        if clip_to_aoi or not has_geojson:
            original_area = calculation_area = filtering_area = geometry_area_ha(roi_original)
        else:
            original_area = filtering_area = geometry_area_ha(roi_original)
            calculation_area = geometry_area_ha(roi_for_calculation)
        mean_carbon = float(reference_stats_raw.get("agb_mean") or 0)
        std_carbon = float(reference_stats_raw.get("agb_stdDev") or 0)
        min_carbon = float(reference_stats_raw.get("agb_min") or 0)
        max_carbon = float(reference_stats_raw.get("agb_max") or 0)
        total_carbon_tons = mean_carbon * calculation_area if "g/kg" not in dataset_info.get("unit", "") else None
        co2_factor = config_service.get_analysis_defaults(db)["carbon_co2_factor"]
        stats_out: dict[str, Any] = {
            "mean": round(mean_carbon, 2),
            "std_dev": round(std_carbon, 2),
            "min": round(min_carbon, 2),
            "max": round(max_carbon, 2),
        }

        return {
            "carbon_estimated": {
                "tile_url": None,
                "statistics": stats_out,
                "unit": dataset_info.get("unit", "Mg C/ha"),
                "vis_params": ref_vis_params,
                "inference_mode": "reference_only",
            },
            "carbon_reference": {
                "tile_url": reference_tile_url,
                "name": dataset_info["name"],
                "full_name": dataset_info["full_name"],
                "year": dataset_info["year"],
                "resolution": dataset_info["resolution"],
                "unit": dataset_info.get("unit", "Mg C/ha"),
                "target_pool": dataset_info.get("target_pool"),
                "gee_id": dataset_info.get("gee_id"),
                "service_url": dataset_info.get("service_url"),
                "provider_type": dataset_info.get("provider_type", "gee"),
                "is_temporal": dataset_info.get("is_temporal", False),
                "requested_year": dataset_info.get("requested_year"),
                "description": dataset_info["description"],
                "vis_params": ref_vis_params,
                "statistics": stats_out,
            },
            "area_info": {
                "calculation_mode": calculation_mode,
                "original_aoi_area_ha": round(original_area, 2),
                "filtering_area_ha": round(filtering_area, 2),
                "calculation_area_ha": round(calculation_area, 2),
                "total_carbon_tons": round(total_carbon_tons, 2) if total_carbon_tons is not None else None,
                "carbon_dioxide_equivalent_tons": round(total_carbon_tons * co2_factor, 2) if total_carbon_tons is not None else None,
                "description": (
                    f"Mode reference-only: total dihitung langsung dari raster "
                    f"referensi {dataset_info.get('name') or reference_dataset} "
                    "pada AOI, tanpa model estimasi SAVEGEO."
                ),
            },
            "model_info": {
                "model_name": "reference_only",
                "algorithm": "direct_raster",
                "calculation_mode": calculation_mode,
                "display_mode": "reference_only",
                "scale": carbon_scale,
                "summary_scale_m": reference_scale,
                "map_resolution_m": reference_resolution,
                "map_resolution_mode": "reference",
                "reference_support_m": reference_resolution,
                "data_value_kind": _carbon_dataset_value_kind(dataset_info),
                "reference_dataset": reference_dataset,
                "reference_dataset_year": dataset_info.get("year"),
                "target_pool": dataset_info.get("target_pool"),
                # No Sentinel-2 inference is performed in reference-only mode;
                # expose the selected reference vintage as the effective year.
                "analysis_year": dataset_info.get("year", dataset_year),
            },
            "data_quality": {
                "valid_pixel_pct": None,
                "gap_filled": None,
                "images_used": None,
                "coefficient_of_variation_pct": round((std_carbon / mean_carbon) * 100, 1) if mean_carbon else None,
                "model_r2": None,
                "model_rmse": None,
            },
        }

    # Cari model dari DB
    model_path = get_active_model_path(db, "carbon", model_name)
    inference_engine = CarbonInferenceEngine(
        model_name=model_name,
        model_path=model_path,
        cloud_mask_technique=cloud_mask_technique,
        quality_checks=bool(data.get("include_quality", False)),
    )
    model_info = inference_engine.get_model_info()

    # Validate model-dataset compatibility before any expensive GEE work.
    _db_model = db.query(UploadedModel).filter_by(
        name=inference_engine.model_name, is_active=True, lifecycle_state="active"
    ).first()
    if _db_model and _db_model.metadata_json:
        _compat_meta = (
            json.loads(_db_model.metadata_json)
            if isinstance(_db_model.metadata_json, str)
            else _db_model.metadata_json
        ) or {}
    else:
        # Fall back to pkl metadata for legacy filesystem models.
        _compat_meta = dict(model_info)

    _compat_meta = model_compatibility.backfill_legacy_metadata(_compat_meta, inference_engine.model_name)

    target_pool = dataset_info.get("target_pool") or _compat_meta.get("target_pool")
    pool_key = {
        "aboveground_biomass_carbon": "agb",
        "belowground_biomass_carbon": "bgb",
        "soil_organic_carbon": "soc",
        "litter_carbon": "litter",
        "deadwood_carbon": "deadwood",
        "agb": "agb",
        "bgb": "bgb",
        "soc": "soc",
        "litter": "litter",
        "deadwood": "deadwood",
    }.get(str(target_pool or "").lower())
    pool_visualization = analysis_defaults["carbon_pool_visualization"].get(pool_key)
    if pool_visualization:
        vis_min = pool_visualization["min"]
        vis_max = pool_visualization["max"]
        vis_palette = pool_visualization["palette"]
    map_resolution_choice = analysis_defaults.get("carbon_pool_map_resolution_m", {}).get(pool_key, "reference")
    reference_support_m = _compat_meta.get("reference_support_m") or _compat_meta.get("training_sample_scale_m") or _compat_meta.get("sample_scale_m") or dataset_info.get("resolution")
    try:
        reference_support_m = int(float(reference_support_m)) if reference_support_m is not None else None
    except (TypeError, ValueError):
        reference_support_m = None
    if map_resolution_choice == "reference" or pool_key is None:
        map_resolution_m = int(float(dataset_info.get("resolution") or carbon_scale))
        map_resolution_mode = "reference"
    else:
        map_resolution_m = int(map_resolution_choice)
        map_resolution_mode = "configured"

    # Non-GEE-trained models (STAC/local-raster feature stacks, e.g. interaction terms
    # like NDVI_x_elevation) cannot be built server-side in GEE — CarbonInferenceEngine
    # would fail deep inside tile construction with a confusing missing-feature error.
    # Reject early with a clear pointer to the correct endpoint instead.
    _model_provider = _compat_meta.get("provider")
    if _model_provider in ("non_gee_stac", "local_raster"):
        raise AnalysisError(
            f"Model '{inference_engine.model_name}' was trained via a non-GEE pipeline "
            f"(provider='{_model_provider}') and cannot be served through this GEE tile "
            "endpoint. Use POST /api/analyze/carbon-local with the same model_name instead.",
            400,
            extra={"provider": _model_provider, "correct_endpoint": "/api/analyze/carbon-local"},
        )

    model_compatibility.validate_model_dataset_compatibility(_compat_meta, reference_dataset, require_gee=False)

    is_gee_deployable = bool(_compat_meta.get("gee_deployable", False))
    co2_factor = analysis_defaults["carbon_co2_factor"]
    vis_params = {"min": vis_min, "max": vis_max, "palette": vis_palette}

    # Reference tile — branched: ArcGIS proxy URL, external sampled stats, or GEE tile
    reference_tile_url = None
    ref_vis_params = vis_params
    arcgis_reference_stats = None
    external_reference_stats = None

    # Build AOI GeoJSON once (shared across branches)
    _aoi_geojson = data["aoi"].get("geojson") or {
        "type": "Polygon",
        "coordinates": [[
            [data["aoi"]["west"], data["aoi"]["south"]],
            [data["aoi"]["east"], data["aoi"]["south"]],
            [data["aoi"]["east"], data["aoi"]["north"]],
            [data["aoi"]["west"], data["aoi"]["north"]],
            [data["aoi"]["west"], data["aoi"]["south"]],
        ]]
    }

    if _is_arcgis_ref and _arcgis_ref_meta:
        # ArcGIS reference: tile proxy + computeHistograms for stats
        reference_tile_url = f"/api/arcgis/tiles/{reference_dataset}/{{z}}/{{y}}/{{x}}"
        ref_vis_params = {
            "min": _arcgis_ref_meta.get("vis_min", 0),
            "max": _arcgis_ref_meta.get("vis_max", 300),
            "palette": _arcgis_ref_meta.get("vis_palette", vis_palette),
        }
        try:
            arcgis_reference_stats = _arcgis_carbon_reference_stats(_arcgis_ref_meta, _aoi_geojson)
            ref_vis_params = arcgis_reference_stats.get("vis_params", ref_vis_params)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"ArcGIS reference stats error: {e}")

    elif _is_cloud_geotiff_ee_ref and _external_ref_meta:
        ref_vis_params = {
            "min": _external_ref_meta.get("vis_min", 0),
            "max": _external_ref_meta.get("vis_max", 300),
            "palette": _external_ref_meta.get("vis_palette", vis_palette),
        }
        if carbon_reference is not None:
            try:
                reference_tile_url = (
                    carbon_reference.clip(roi_for_calculation)
                    .visualize(**_gee_visualize_params(ref_vis_params))
                    .getMapId()["tile_fetcher"].url_format
                )
            except Exception as _ctee_vis_err:  # noqa: BLE001
                logger.warning(
                    f"cloud_geotiff_ee tile URL failed for '{reference_dataset}': {_ctee_vis_err}"
                )

    elif _is_external_ref and _external_ref_meta:
        # External raster reference: sampled point statistics only.
        # If the registry defines gee_vis_id, also generate a GEE tile for visualization.
        ref_vis_params = {
            "min": _external_ref_meta.get("vis_min", 0),
            "max": _external_ref_meta.get("vis_max", 80),
            "palette": _external_ref_meta.get("vis_palette", vis_palette),
        }
        _gee_vis_id = _external_ref_meta.get("gee_vis_id")
        _gee_vis_band = _external_ref_meta.get("gee_vis_band", "agb")
        if _gee_vis_id:
            try:
                _gee_vis_img = ee.Image(_gee_vis_id).select(_gee_vis_band).clip(roi_for_calculation)
                _transform = _external_ref_meta.get("transform", "none")
                if _transform.startswith("multiply_"):
                    try:
                        _factor = float(_transform.split("_", 1)[1])
                        _gee_vis_img = _gee_vis_img.multiply(_factor)
                    except ValueError:
                        pass
                _gee_vis_img = _gee_vis_img.rename("agb")
                reference_tile_url = (
                    _gee_vis_img.visualize(**_gee_visualize_params(ref_vis_params))
                    .getMapId()["tile_fetcher"].url_format
                )
            except Exception as _gee_vis_err:  # noqa: BLE001
                logger.warning(
                    f"GEE tile visualization failed for external ref '{reference_dataset}': {_gee_vis_err}"
                )
        try:
            _ext_provider = ExternalRasterProvider()
            external_reference_stats = _ext_provider.get_stats_for_aoi(
                _external_ref_meta, _aoi_geojson
            )
        except NotImplementedError as nie:
            logger.info(f"External raster stats not available for '{reference_dataset}': {nie}")
            external_reference_stats = {
                "note": str(nie),
                "unit": _external_ref_meta.get("unit", ""),
            }
        except Exception as e:  # noqa: BLE001
            logger.warning(f"External raster stats error for '{reference_dataset}': {e}")
            external_reference_stats = None

    else:
        # GEE reference (original code — unchanged)
        try:
            reference_display = carbon_reference.clip(roi_for_calculation)
            if data.get("auto_vis", False):
                ref_stats_raw = reference_display.reduceRegion(
                    reducer=ee.Reducer.percentile([2, 98]),
                    geometry=roi_for_calculation, scale=max(
                        carbon_scale,
                        int(float(dataset_info.get("resolution") or carbon_scale)),
                    ),
                    maxPixels=config_service.get_analysis_defaults(db)["max_pixels"],
                    bestEffort=True,
                    tileScale=8,
                ).getInfo()
                ref_min = ref_stats_raw.get("agb_p2", vis_min) or vis_min
                ref_max = ref_stats_raw.get("agb_p98", vis_max) or vis_max
                ref_vis_params = {"min": ref_min, "max": ref_max, "palette": vis_palette}
            reference_tile_url = reference_display.visualize(**_gee_visualize_params(ref_vis_params)).getMapId()["tile_fetcher"].url_format
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Reference tile error: {e}")

    if clip_to_aoi or not has_geojson:
        original_area = calculation_area = filtering_area = geometry_area_ha(roi_original)
    else:
        original_area = filtering_area = geometry_area_ha(roi_original)
        calculation_area = geometry_area_ha(roi_for_calculation)

    calibration_info = None
    if is_gee_deployable:
        # ── GEE tile-map inference (linear/ridge/lasso) ──────────────────
        carbon_estimated = inference_engine.predict_for_region(
            roi=roi_for_calculation, year=year,
            start_month=start_month, end_month=end_month,
            cloud_threshold=cloud_threshold
        )
        if data.get("calibration_model_id"):
            from app.services.carbon_calibration_runtime import resolve_calibration_for_raster

            calibration_artifact, calibration_info = resolve_calibration_for_raster(
                db,
                data,
                model_pin=data.get("_server_model_pin"),
                target_pool=_compat_meta.get("target_pool") or dataset_info.get("target_pool"),
                unit=_compat_meta.get("target_unit") or dataset_info.get("unit", "Mg/ha"),
                source_provenance=list(inference_engine.inference_quality.provider_scenes or []),
            )
            if calibration_artifact is not None:
                carbon_estimated = (
                    carbon_estimated
                    .multiply(calibration_artifact["slope"])
                    .add(calibration_artifact["intercept"])
                    .max(calibration_artifact["clip_min"])
                    .rename("carbon_estimated")
                )

        carbon_estimated_display = carbon_estimated.clip(roi_original) if (clip_to_aoi and has_geojson) else carbon_estimated
        carbon_estimated_display = apply_carbon_map_grid(carbon_estimated_display, map_resolution_m)

        # Default vis_max is a static config value (e.g. 200) that rarely
        # matches this AOI's actual carbon density range, so the legend
        # ends up mostly unused (everything crammed into the low end of the
        # palette) or clipped (everything pegged at the top color). When the
        # caller hasn't explicitly pinned vis_min/vis_max, stretch the
        # estimated tile to this AOI's own robust 2nd/98th percentile
        # instead of the fixed default — same approach already used for the
        # reference-dataset tile below.
        carbon_reducer = (
            ee.Reducer.mean()
            .combine(ee.Reducer.stdDev(), "", True)
            .combine(ee.Reducer.min(), "", True)
            .combine(ee.Reducer.max(), "", True)
            .combine(ee.Reducer.percentile([25, 50, 75]), "", True)
            .combine(ee.Reducer.histogram(32, None, 10000), "", True)
        )
        # The map API uses auto_vis by default. Include robust percentiles in
        # the same reduceRegion call so a few extreme pixels do not flatten
        # the density map's color stretch across the rest of the AOI.
        include_percentiles = bool(data.get("include_percentiles", False)) or auto_vis
        if include_percentiles:
            carbon_reducer = carbon_reducer.combine(ee.Reducer.percentile([2, 5, 95, 98]), "", True)
        try:
            carbon_stats = carbon_estimated.clip(roi_for_calculation).reduceRegion(
                reducer=carbon_reducer,
                geometry=roi_for_calculation,
                scale=carbon_scale,
                maxPixels=config_service.get_analysis_defaults(db)["max_pixels"],
                bestEffort=True,
                tileScale=8,
            ).getInfo()
        except Exception as stats_err:  # noqa: BLE001
            # A large AOI can still exceed EE's aggregation memory even with
            # bestEffort/tileScale. Keep the map result usable and expose the
            # missing summary as null instead of failing the whole request.
            logger.warning("Carbon statistics reduceRegion failed: %s", type(stats_err).__name__)
            carbon_stats = {}

        # The frontend sends the configured range as a fallback, but that does
        # not mean the user pinned it. In auto mode use this AOI's observed
        # range so the full palette, including yellow at the maximum, is used.
        _user_pinned_vis = ("vis_min" in data or "vis_max" in data) and not auto_vis
        _default_vis = vis_params
        if auto_vis and not _user_pinned_vis:
            # Use a robust percentile stretch for display while retaining the
            # actual min/max in statistics. The user can choose a stronger
            # 5-95 contrast or the full data range from the map controls.
            if visualization_mode == "min_max":
                _est_min = carbon_stats.get("carbon_estimated_min")
                _est_max = carbon_stats.get("carbon_estimated_max")
            elif visualization_mode == "p5_95":
                _est_min = carbon_stats.get("carbon_estimated_p5")
                _est_max = carbon_stats.get("carbon_estimated_p95")
            else:
                _est_min = carbon_stats.get("carbon_estimated_p2")
                _est_max = carbon_stats.get("carbon_estimated_p98")
            if _est_min is None or _est_max is None or _est_max <= _est_min:
                _est_min = carbon_stats.get("carbon_estimated_min")
                _est_max = carbon_stats.get("carbon_estimated_max")
            if _est_min is not None and _est_max is not None and _est_max > _est_min:
                _default_vis = {"min": _est_min, "max": _est_max, "palette": vis_palette}

        estimated_vis_params = _estimated_carbon_vis_params(
            _default_vis,
            ref_vis_params,
            dataset_info,
            # Auto visualization is based on the estimated layer's own range;
            # matching the reference range here would undo that stretch.
            match_reference=match_reference_vis and not auto_vis,
        )

        mean_carbon = carbon_stats.get("carbon_estimated_mean")
        total_carbon_tons = mean_carbon * calculation_area if mean_carbon is not None else None

        try:
            estimated_map_id = carbon_estimated_display.visualize(**_gee_visualize_params(estimated_vis_params)).getMapId()
            estimated_tile_url = estimated_map_id["tile_fetcher"].url_format
        except Exception as tile_err:  # noqa: BLE001
            logger.warning("Carbon estimated tile failed: %s", type(tile_err).__name__)
            estimated_tile_url = None

        def _rounded_stat(key: str) -> float | None:
            value = carbon_stats.get(key)
            return round(float(value), 2) if value is not None else None

        stats_out = {
            "mean": _rounded_stat("carbon_estimated_mean"),
            "std_dev": _rounded_stat("carbon_estimated_stdDev"),
            "min": _rounded_stat("carbon_estimated_min"),
            "max": _rounded_stat("carbon_estimated_max"),
            "percentiles": {
                "p2": _rounded_stat("carbon_estimated_p2"),
                "p5": _rounded_stat("carbon_estimated_p5"),
                "p25": _rounded_stat("carbon_estimated_p25"),
                "median": _rounded_stat("carbon_estimated_p50"),
                "p75": _rounded_stat("carbon_estimated_p75"),
                "p95": _rounded_stat("carbon_estimated_p95"),
                "p98": _rounded_stat("carbon_estimated_p98"),
            },
        }
        raw_histogram = carbon_stats.get("carbon_estimated_histogram")
        if isinstance(raw_histogram, dict):
            bucket_means = raw_histogram.get("bucketMeans") or raw_histogram.get("bucket_means") or []
            histogram_counts = raw_histogram.get("histogram") or raw_histogram.get("counts") or []
        elif isinstance(raw_histogram, list):
            bucket_means = [item[0] for item in raw_histogram if isinstance(item, (list, tuple)) and len(item) >= 2]
            histogram_counts = [item[1] for item in raw_histogram if isinstance(item, (list, tuple)) and len(item) >= 2]
        else:
            bucket_means, histogram_counts = [], []
        if len(bucket_means) == len(histogram_counts) and bucket_means:
            stats_out["histogram"] = {
                "bucket_means": [float(value) for value in bucket_means],
                "counts": [float(value) for value in histogram_counts],
                "pixel_count": round(sum(float(value) for value in histogram_counts)),
                "sampled": False,
            }
        if not stats_out.get("histogram"):
            # Histogram reducers are not supported by every model/provider
            # path. Fall back to a small deterministic sample of the actual
            # predicted raster so the UI never substitutes a made-up curve.
            try:
                import numpy as np

                sample_features = carbon_estimated.select(["carbon_estimated"]).sample(
                    region=roi_for_calculation,
                    scale=carbon_scale,
                    numPixels=3000,
                    seed=42,
                    geometries=False,
                    tileScale=8,
                ).getInfo().get("features", [])
                sample_values = []
                for feature in sample_features:
                    properties = feature.get("properties", {})
                    value = properties.get("carbon_estimated")
                    if value is None and properties:
                        value = next(iter(properties.values()))
                    try:
                        number = float(value)
                    except (TypeError, ValueError):
                        continue
                    if np.isfinite(number):
                        sample_values.append(number)
                if sample_values:
                    counts, edges = np.histogram(sample_values, bins=24)
                    stats_out["histogram"] = {
                        "bucket_means": ((edges[:-1] + edges[1:]) / 2).astype(float).tolist(),
                        "counts": counts.astype(int).tolist(),
                        "pixel_count": len(sample_values),
                        "sampled": True,
                    }
                    sampled_percentiles = [
                        float(np.quantile(sample_values, quantile)) for quantile in (0.25, 0.5, 0.75)
                    ]
                    percentiles: dict[str, Any] = dict(stats_out.get("percentiles") or {})
                    percentiles.update({
                        key: round(float(value), 2) if percentiles.get(key) is None else percentiles[key]
                        for key, value in zip(("p25", "median", "p75"), sampled_percentiles, strict=True)
                    })
                    stats_out["percentiles"] = percentiles
            except Exception as histogram_err:  # noqa: BLE001
                logger.warning("Carbon histogram sample fallback failed: %s", type(histogram_err).__name__)
    else:
        # ── Server-side sampled sklearn inference (RF, GB, etc.) ─────────
        sampled_stats = inference_engine.predict_for_region_sampled(
            roi=roi_for_calculation, year=year,
            start_month=start_month, end_month=end_month,
            cloud_threshold=cloud_threshold,
            scale=carbon_scale,
            n_samples=3000,
        )

        mean_carbon = sampled_stats["mean"]
        total_carbon_tons = mean_carbon * calculation_area
        estimated_tile_url = None
        estimated_vis_params = _estimated_carbon_vis_params(
            vis_params, ref_vis_params, dataset_info, match_reference=match_reference_vis
        )

        stats_out = {
            "mean": round(sampled_stats["mean"], 2),
            "std_dev": round(sampled_stats["std"], 2),
            "min": round(sampled_stats["min"], 2),
            "max": round(sampled_stats["max"], 2),
            "n_pixels": sampled_stats["n_pixels"],
            "histogram": sampled_stats.get("histogram"),
            "percentiles": sampled_stats.get("percentiles"),
        }

    target_unit = _compat_meta.get("target_unit") or dataset_info.get("unit", "Mg/ha")
    if "g/kg" in target_unit or "g/kg" in dataset_info.get("unit", ""):
        total_carbon_tons = None

    _stat_mean = stats_out.get("mean") or 0
    _stat_std = stats_out.get("std_dev") or 0
    _cv_pct = round((_stat_std / _stat_mean) * 100, 1) if _stat_mean else None
    statistics_available = any(
        stats_out.get(key) is not None for key in ("mean", "std_dev", "min", "max")
    )
    quality = inference_engine.inference_quality

    return {
        "carbon_estimated": {
            "tile_url": estimated_tile_url,
            "statistics": stats_out,
            "unit": target_unit,
            "vis_params": estimated_vis_params,
            "inference_mode": "gee_tile" if is_gee_deployable else "sampled_sklearn",
        },
        "carbon_reference": {
            "tile_url": reference_tile_url,
            "name": dataset_info["name"],
            "full_name": dataset_info["full_name"],
            "year": dataset_info["year"],
            "resolution": dataset_info["resolution"],
            "unit": dataset_info.get("unit", "Mg/ha"),
            "target_pool": dataset_info.get("target_pool"),
            "gee_id": dataset_info.get("gee_id"),
            "arcgis_service_url": dataset_info.get("arcgis_service_url"),
            "service_url": dataset_info.get("service_url"),
            "provider_type": dataset_info.get("provider_type", "gee"),
            "is_temporal": dataset_info.get("is_temporal", False),
            "requested_year": dataset_info.get("requested_year"),
            "description": dataset_info["description"],
            "vis_params": ref_vis_params,
            "statistics": arcgis_reference_stats or external_reference_stats,
        },
        "area_info": {
            "calculation_mode": calculation_mode,
            "original_aoi_area_ha": round(original_area, 2),
            "filtering_area_ha": round(filtering_area, 2),
            "calculation_area_ha": round(calculation_area, 2),
            "total_carbon_tons": round(total_carbon_tons, 2) if total_carbon_tons is not None else None,
            "carbon_dioxide_equivalent_tons": round(total_carbon_tons * co2_factor, 2) if total_carbon_tons is not None else None,
        },
        "model_info": {
            "model_name": inference_engine.model_name,
            "model_version": _db_model.version if _db_model else None,
            "algorithm": model_info["algorithm"],
            "visualization_mode": visualization_mode,
            "trained_at": model_info.get("trained_at"),
            "training_samples": model_info.get("n_samples"),
            "cv_metrics": model_info.get("cv_metrics", {}),
            "feature_importance": model_info.get("feature_importance", {}),
            "inference_date_range": f"{year}-{start_month:02d} to {year}-{end_month:02d}",
            # Audit: "carbon reference vs model-estimate labeling for 2025/2026" -
            # `year` here is the satellite-imagery year the model ran inference on;
            # `reference_dataset`'s own vintage (see carbon_reference.year, e.g.
            # WCMC circa-2010) is almost always older. Exposing `analysis_year`
            # explicitly lets the frontend show "this is a model prediction for
            # {analysis_year} imagery, trained on {reference_dataset} ground truth
            # from {reference.year}" instead of implying a direct measurement.
            "analysis_year": year,
            "analysis_year_partial": year == datetime.now(UTC).year,
            "analysis_year_mode": "annual_covariate_inference",
            "reference_dataset": reference_dataset,
            "scale": carbon_scale,
            "summary_scale_m": carbon_scale,
            "map_resolution_m": map_resolution_m,
            "map_resolution_mode": map_resolution_mode,
            "reference_support_m": reference_support_m,
            "data_value_kind": "modeled",
            "map_resolution_crs": WEB_MAP_CRS,
            "images_used": quality.images_used,
            "statistics_available": statistics_available,
            "co2_conversion_factor": co2_factor,
            "gee_deployable": is_gee_deployable,
            **({"calibration": calibration_info} if calibration_info is not None else {}),
        },
        # P0 "confidence & data quality": cv_metrics above is the model's own
        # training-time accuracy (R²/RMSE, static per model); this block is
        # per-run signal about *this specific* AOI/date-range composite.
        # `coefficient_of_variation_pct` describes spatial variability inside
        # the AOI, not a statistical confidence interval - reporting a formal
        # CI would falsely assume spatially independent pixels, which isn't
        # true for imagery (neighboring pixels are strongly correlated).
        "data_quality": {
            "valid_pixel_pct": quality.valid_pixel_pct,
            "gap_filled": quality.gap_filled,
            "images_used": quality.images_used,
            "source_provenance": list(quality.provider_scenes),
            "coefficient_of_variation_pct": _cv_pct,
            "model_r2": (model_info.get("cv_metrics") or {}).get("r2_mean"),
            "model_rmse": (model_info.get("cv_metrics") or {}).get("rmse_mean"),
            "cloud_mask_technique": cloud_mask_technique,
            "analysis_year_partial": year == datetime.now(UTC).year,
        },
    }


def analyze_carbon_local(db: Session, data: dict) -> dict:
    """Run explicitly named local/STAC carbon models or optional HLS Granite.

    STAC-trained sklearn models do not require EE. IBM Granite is the separate
    exception: TerraTorch inference is local, but its HLS composite is fetched
    from Earth Engine. No model silently falls back to another provider.

    Both paths keep the established carbon response envelope. Granite returns
    its pixel-wise HLS inference as a persisted, on-demand tile layer alongside
    the same carbon statistics.
    """
    if data.get("model_name") == GRANITE_BIOMASS_MODEL_NAME:
        from app.services.granite_biomass_service import analyze_granite_biomass

        return analyze_granite_biomass(db, data)

    import time as _time

    _t0 = _time.perf_counter()

    if "aoi" not in data:
        raise AnalysisError("Missing required field: aoi", 400)
    model_name = data.get("model_name")
    if not model_name:
        raise AnalysisError("Missing required field: model_name (no default — must name a non-GEE model explicitly)", 400)

    aoi = data["aoi"]
    if "geojson" in aoi:
        from app.providers.external_carbon_provider import _geojson_to_bbox
        bbox = _geojson_to_bbox(aoi["geojson"])
    else:
        bbox = (aoi["west"], aoi["south"], aoi["east"], aoi["north"])

    start_date = data.get("start_date", "2022-01-01")
    end_date = data.get("end_date", "2022-12-31")
    scale = float(data.get("scale", 10))
    n_samples = int(data.get("n_samples", 2000))
    vis_min = int(data.get("vis_min", config_service.get_analysis_defaults(db)["carbon_vis_min"]))
    vis_max = int(data.get("vis_max", config_service.get_analysis_defaults(db)["carbon_vis_max"]))
    vis_palette = data.get("vis_palette", config_service.get_analysis_defaults(db)["carbon_vis_palette"])

    from pyproj import Geod

    model_path = get_active_model_path(db, "carbon", model_name)
    engine = LocalCarbonInferenceEngine(model_name=model_name, model_path=model_path)
    meta = model_compatibility.backfill_legacy_metadata(dict(engine.model.metadata), engine.model_name)
    if meta.get("gee_deployable"):
        raise AnalysisError(
            f"Model '{engine.model_name}' is GEE-trained (gee_deployable=True). "
            "Use /api/analyze/carbon for GEE-based models.",
            400,
        )

    try:
        stats = engine.predict_for_region_sampled(
            bbox, start_date, end_date, scale=scale, n_samples=n_samples,
        )
    except ValueError as e:
        raise AnalysisError(str(e), 422)

    west, south, east, north = bbox
    geod = Geod(ellps="WGS84")
    area_m2, _ = geod.polygon_area_perimeter(
        [west, east, east, west, west], [south, south, north, north, south]
    )
    calculation_area_ha = abs(area_m2) / 10000
    co2_factor = config_service.get_analysis_defaults(db)["carbon_co2_factor"]
    total_carbon_tons = stats["mean"] * calculation_area_ha

    target_dataset_key = meta.get("target_dataset_key")
    dataset_info = get_dataset_meta(target_dataset_key) if target_dataset_key else {}

    return {
        "carbon_estimated": {
            "tile_url": None,
            "statistics": {
                "mean": round(stats["mean"], 2),
                "std_dev": round(stats["std"], 2),
                "min": round(stats["min"], 2),
                "max": round(stats["max"], 2),
                "n_pixels": stats["n_pixels"],
            },
            "unit": meta.get("target_unit", "Mg/ha"),
            "vis_params": {"min": vis_min, "max": vis_max, "palette": vis_palette},
            "inference_mode": "sampled_stac",
        },
        "carbon_reference": {
            "tile_url": None,
            "name": dataset_info.get("name", target_dataset_key),
            "full_name": dataset_info.get("full_name", target_dataset_key),
            "year": dataset_info.get("year"),
            "resolution": dataset_info.get("resolution"),
        },
        "area_info": {
            "calculation_mode": "full_tiles",
            "original_aoi_area_ha": round(calculation_area_ha, 2),
            "filtering_area_ha": round(calculation_area_ha, 2),
            "calculation_area_ha": round(calculation_area_ha, 2),
            "total_carbon_tons": round(total_carbon_tons, 2),
            "carbon_dioxide_equivalent_tons": round(total_carbon_tons * co2_factor, 2),
        },
        "model_info": {
            "model_name": engine.model_name,
            "algorithm": meta.get("algorithm"),
            "trained_at": meta.get("trained_at"),
            "training_samples": meta.get("n_samples"),
            "cv_metrics": meta.get("cv_metrics", {}),
            "feature_importance": meta.get("feature_importance") or {},
            "inference_date_range": f"{start_date} to {end_date}",
            "reference_dataset": target_dataset_key,
            "scale": scale,
            "images_used": None,
            "co2_conversion_factor": co2_factor,
            "gee_deployable": False,
            "provider": meta.get("provider"),
            "caveat_note": meta.get("caveat_note"),
        },
        "processing_time": round(_time.perf_counter() - _t0, 1),
    }


def analyze_carbon_delta(db: Session, data: dict) -> dict:
    if get_builtin_carbon_model(data.get("model_name"), db=db):
        raise AnalysisError("Model BGB/SOC ini menggunakan periode referensi tetap. Pilih periode dataset untuk analisis tunggal; delta tahunan belum didukung.", 422)
    if "aoi" not in data:
        raise AnalysisError("Missing required field: aoi", 400)

    year_max_default = datetime.now(UTC).year
    start_year = int(data.get("start_year", year_max_default - 1))
    end_year = int(data.get("end_year", year_max_default))
    interval = max(1, int(data.get("interval", 1)))
    if start_year >= end_year:
        raise AnalysisError("start_year harus lebih kecil dari end_year", 400)

    # Same Sentinel-2 SR floor as analyze_carbon (2017, not 2015 - see note there).
    year_min, year_max = 2017, year_max_default
    start_year = max(year_min, min(year_max, start_year))
    end_year = max(year_min, min(year_max, end_year))

    start_month = int(data.get("start_month", 1))
    end_month = int(data.get("end_month", 12))
    cloud_threshold = int(data.get("cloud_threshold", config_service.get_analysis_defaults(db)["cloud_threshold"]))
    carbon_scale = int(data.get("scale", config_service.get_analysis_defaults(db)["carbon_scale"]))
    model_name = data.get("model_name")
    cloud_mask_technique = resolve_cloud_mask_technique(data.get("cloud_mask_technique"))

    if not (1 <= start_month <= 12 and 1 <= end_month <= 12 and start_month <= end_month):
        raise AnalysisError("Rentang bulan tidak valid", 400)

    roi = create_geometry_from_payload(data["aoi"])

    model_path = get_active_model_path(db, "carbon", model_name)
    inference_engine = CarbonInferenceEngine(
        model_name=model_name,
        model_path=model_path,
        cloud_mask_technique=cloud_mask_technique,
        quality_checks=bool(data.get("include_quality", False)),
    )
    model_info = inference_engine.get_model_info()

    # Timelapse tiles are opt-in - each one costs a real getMapId() round trip
    # per year, unnecessary for a chart-only caller.
    include_tiles = bool(data.get("include_tiles", False))
    analysis_defaults = config_service.get_analysis_defaults(db)
    tile_vis_params = {
        "min": int(data.get("vis_min", analysis_defaults["carbon_vis_min"])),
        "max": int(data.get("vis_max", analysis_defaults["carbon_vis_max"])),
        "palette": data.get("vis_palette", analysis_defaults["carbon_vis_palette"]),
    }

    years = list(range(start_year, end_year + 1, interval))
    if years[-1] != end_year:
        years.append(end_year)

    series = []
    for year in years:
        series.append(calculate_carbon_summary_for_year(
            db=db,
            inference_engine=inference_engine,
            roi=roi,
            year=year,
            start_month=start_month,
            end_month=end_month,
            cloud_threshold=cloud_threshold,
            carbon_scale=carbon_scale,
            include_tile=include_tiles,
            vis_params=tile_vis_params,
        ))

    deltas = []
    for previous, current in itertools.pairwise(series):
        total_delta = current["total_carbon_tons"] - previous["total_carbon_tons"]
        density_delta = current["mean_density"] - previous["mean_density"]
        co2_delta = current["carbon_dioxide_equivalent_tons"] - previous["carbon_dioxide_equivalent_tons"]
        deltas.append({
            "from_year": previous["year"],
            "to_year": current["year"],
            "delta_total_carbon_tons": round(total_delta, 2),
            "delta_mean_density": round(density_delta, 2),
            "delta_co2e_tons": round(co2_delta, 2),
            "delta_total_carbon_percent": round((total_delta / previous["total_carbon_tons"]) * 100, 2) if previous["total_carbon_tons"] else 0,
            "direction": "increase" if total_delta > 0 else ("decrease" if total_delta < 0 else "stable"),
        })

    return {
        "series": series,
        "deltas": deltas,
        "summary": {
            "start_year": series[0]["year"] if series else start_year,
            "end_year": series[-1]["year"] if series else end_year,
            "start_total_carbon_tons": series[0]["total_carbon_tons"] if series else 0,
            "end_total_carbon_tons": series[-1]["total_carbon_tons"] if series else 0,
            "net_delta_total_carbon_tons": round((series[-1]["total_carbon_tons"] - series[0]["total_carbon_tons"]) if len(series) > 1 else 0, 2),
            "net_delta_co2e_tons": round((series[-1]["carbon_dioxide_equivalent_tons"] - series[0]["carbon_dioxide_equivalent_tons"]) if len(series) > 1 else 0, 2),
        },
        "parameters": {
            "start_month": start_month,
            "end_month": end_month,
            "cloud_threshold": cloud_threshold,
            "scale": carbon_scale,
            "interval": interval,
        },
        # Keep the timelapse legend tied to the exact parameters used by
        # Image.visualize() above. The client must not reconstruct these from
        # a separately cached configuration value.
        "visualization": {
            "min": tile_vis_params["min"],
            "max": tile_vis_params["max"],
            "palette": tile_vis_params["palette"],
            "legend_bins": analysis_defaults["carbon_legend_bins"],
        },
        "model_info": {
            "model_name": inference_engine.model_name,
            "algorithm": model_info.get("algorithm"),
            "scale": carbon_scale,
            "cloud_mask_technique": cloud_mask_technique,
        },
    }
