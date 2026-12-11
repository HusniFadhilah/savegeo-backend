"""Land cover analysis service.

Ported (business logic unchanged) from legacy `backend/app.py`:
  - get_landcover_image / summarize_landcover_classes / landcover_visual_image /
    summarize_landcover_image: lines ~921-1253
  - analyze_landcover route body: lines ~3626-3795
  - analyze_landcover_transition route body: lines ~3796-3953
  - analyze_landcover_change_map route body: lines ~3953-4053

`clamp_landcover_year` lived directly in legacy app.py (not the registry module),
so it is reproduced here rather than imported from
`app.registries.landcover_dataset_registry`.
"""
from __future__ import annotations

import itertools
import logging
import math
from datetime import UTC, date, datetime, timedelta

import ee
from pyproj import CRS

from app.core.config import get_settings
from app.registries.landcover_dataset_registry import (
    LAND_COVER_DATASET_OPTIONS,
    LAND_COVER_LEGENDS,
    LAND_COVER_NATIVE_SCALE,
    LAND_COVER_VIS,
    MAPBIOMAS_41_ASSET,
    _landcover_year_bound,
    glad_glcluc_geotiff_uri,
    should_skip_lulc_class,
    supported_glc_fcs30d_year,
)
from app.services.arcgis_helpers import compute_arcgis_landcover_summary
from app.services.dynamic_world_rules import indonesia_snow_ice_note, mask_indonesia_snow_ice
from app.services.gee_common import (
    AnalysisError,
    build_date_range,
    create_geometry_from_payload,
    get_tile_url,
    public_analysis_error,
)

logger = logging.getLogger(__name__)
# EE's projection database does not recognize EPSG:6933 by code. Its WKT
# definition uses the identical global equal-area grid and parses in EE.
LC_EQUAL_AREA_CRS = CRS.from_epsg(6933).to_wkt(version="WKT1_GDAL")


def landcover_statistics_scale(area_m2: float, requested_scale: int, max_pixels: int) -> int:
    """Bound broad-area reductions while keeping ordinary AOIs at requested scale."""
    if not math.isfinite(area_m2) or area_m2 <= 0 or requested_scale <= 0 or max_pixels <= 0:
        raise AnalysisError("Luas AOI atau skala statistik tidak valid.", 422)
    if area_m2 / requested_scale**2 <= min(max_pixels, 50_000_000):
        return requested_scale
    budget = min(max_pixels, 5_000_000)
    minimum = math.sqrt(area_m2 / budget)
    return max(requested_scale, math.ceil(minimum / requested_scale) * requested_scale)

# Legacy defaults (env-var backed in Flask; no DB-backed system_config override
# ported yet, so these mirror `os.getenv("DEFAULT_YEAR_MIN", 2015)` /
# `os.getenv("DEFAULT_YEAR_MAX", datetime.now().year)`).
_DEFAULT_YEAR_MIN = 2015
_ESA_THRESHOLD_YEAR = 2021
_ESRI_COLLECTION_ID = LAND_COVER_DATASET_OPTIONS.get("ESRI_LandCover", {}).get(
    "gee_id", "projects/sat-io/open-datasets/landcover/ESRI_Global-LULC_10m_TS"
)
_GEOSAVE_DYNAMIC_WORLD_DATASETS = {"GeoSave_Copernicus_DynamicWorld"}


def get_direct_landcover_reference_layer(
    dataset: str,
    year: int,
    start_month: int = 1,
    end_month: int = 12,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """Build a global LULC tile layer without AOI statistics."""
    from app.services.landcover_model_service import MODEL_KEYS, refresh_model_catalog
    if dataset in MODEL_KEYS:
        refresh_model_catalog()
    if dataset not in LAND_COVER_DATASET_OPTIONS:
        raise AnalysisError(f"Dataset land cover '{dataset}' tidak ditemukan.", 404)
    meta = LAND_COVER_DATASET_OPTIONS[dataset]
    if meta.get("provider_type", "").startswith("arcgis") and not meta.get("gee_id") and not meta.get("analysis_dataset"):
        legend = {
            str(class_value): {
                "label": class_info.get("label"),
                "color": class_info.get("color"),
                "class_value": int(class_value),
            }
            for class_value, class_info in LAND_COVER_LEGENDS.get(dataset, {}).items()
        }
        return {
            "dataset": dataset,
            "dataset_name": meta.get("name", dataset),
            "tile_url": f"/api/arcgis/tiles/{dataset}/{{z}}/{{y}}/{{x}}?year={year}",
            "year": year,
            "requested_year": year,
            "resolution": f"{LAND_COVER_NATIVE_SCALE.get(dataset, meta.get('resolution', 30))}m",
            "provider_type": meta.get("provider_type"),
            "legend": legend,
            "direct": True,
            "statistics_available": False,
        }

    # A global rectangle is only used to keep the existing dataset loaders'
    # filterBounds/clip calls valid; no area reduction or AOI statistics run.
    bounds = [94.7, -11.1, 141.1, 6.2] if dataset in {"AlphaEarth_RF", "Sentinel1_2_RF"} and meta.get("coverage") == "Indonesia" else [-179.999, -85, 179.999, 85]
    world = ee.Geometry.Rectangle(bounds, proj="EPSG:4326", geodesic=False)
    image, metadata = get_landcover_image(
        dataset,
        int(year),
        world,
        start_month=start_month,
        end_month=end_month,
        start_date=start_date,
        end_date=end_date,
        include_diagnostics=False,
    )
    visual_image, visual_params = landcover_visual_image(dataset, image)
    tile = get_tile_url(visual_image, visual_params, metadata.get("dataset_name", dataset))
    if not tile or not tile.get("tile_url"):
        raise AnalysisError(f"Tile dataset land cover '{dataset}' tidak tersedia.", 502)
    legend = {
        str(class_value): {
            "label": class_info.get("label"),
            "color": class_info.get("color"),
            "class_value": int(class_value),
        }
        for class_value, class_info in LAND_COVER_LEGENDS.get(dataset, {}).items()
    }
    return {
        "dataset": dataset,
        "dataset_name": metadata.get("dataset_name", meta.get("name", dataset)),
        "tile_url": tile["tile_url"],
        "year": metadata.get("year"),
        "requested_year": metadata.get("requested_year", year),
        "resolution": f"{LAND_COVER_NATIVE_SCALE.get(dataset, meta.get('resolution', 30))}m",
        "provider_type": metadata.get("provider_type", meta.get("provider_type")),
        "date_range": metadata.get("date_range"),
        "collection_version": metadata.get("collection_version"),
        "model_version": metadata.get("model_version"),
        "quality_note": metadata.get("quality_note"),
        "analysis_source": metadata.get("analysis_source"),
        "legend": legend,
        "vis_params": visual_params,
        "direct": True,
        "statistics_available": False,
    }


def _default_year_max() -> int:
    return datetime.now(UTC).year


def clamp_landcover_year(dataset: str, year: int) -> int:
    if dataset == "GLC_FCS30D":
        return supported_glc_fcs30d_year(year)

    meta = LAND_COVER_DATASET_OPTIONS.get(dataset, {})
    requested = int(year)
    min_year = int(meta.get("year_min", _DEFAULT_YEAR_MIN))
    max_year = _landcover_year_bound(meta.get("year_max", _default_year_max()))
    return max(min_year, min(max_year, requested))


# ─────────────────────────────────────────────
# Core GEE helpers (ported ~verbatim)
# ─────────────────────────────────────────────

DW_PROB_BANDS = ["water", "trees", "grass", "flooded_vegetation", "crops", "shrub_and_scrub", "built", "bare", "snow_and_ice"]


def _dw_class_confidence(collection, labels):
    """Mean probability of the selected modal class, not any class at any time."""
    probabilities = collection.select(DW_PROB_BANDS).mean()
    confidence = ee.Image(0)
    for code, band in enumerate(DW_PROB_BANDS):
        confidence = confidence.where(labels.eq(code), probabilities.select(band))
    return confidence.updateMask(labels.mask()).rename("confidence")

# Used only to report "% low-confidence pixels" as a diagnostic when the
# caller hasn't set an explicit dw_probability_threshold - the review that
# flagged this (finding #8: no DW confidence surfaced) wants it visible even
# when no masking cutoff is applied, not just after the fact.
_DW_DIAGNOSTIC_CONFIDENCE_THRESHOLD = 0.5


def _dw_confidence_stats(dw_collection, aoi, scale: int, threshold: float | None) -> dict:
    """Mean/min confidence + % of pixels below `threshold` (or the 0.5
    diagnostic default) for a Dynamic World collection's per-pixel max class
    probability - computed over the FULL collection before any threshold
    mask is applied, so "% low confidence" is meaningful (a post-mask
    computation would always read ~0%, since those pixels were just removed).
    Best-effort: returns all-None on failure rather than blocking the request."""
    settings = get_settings()
    effective_threshold = threshold if (threshold is not None and 0 < threshold < 1) else _DW_DIAGNOSTIC_CONFIDENCE_THRESHOLD
    try:
        labels = mask_indonesia_snow_ice(dw_collection.select("label").mode())
        max_prob = _dw_class_confidence(dw_collection, labels).clip(aoi)
        quality = max_prob.rename("confidence").addBands(
            max_prob.lt(effective_threshold).rename("low_confidence")
        )
        stats = quality.reduceRegion(
            reducer=ee.Reducer.mean().combine(ee.Reducer.minMax(), sharedInputs=True),
            geometry=aoi, scale=scale, maxPixels=int(settings.max_pixels), bestEffort=True, tileScale=4,
        ).getInfo()
        mean_c = stats.get("confidence_mean")
        return {
            "mean_confidence": round(float(mean_c), 3) if mean_c is not None else None,
            "min_confidence": round(float(stats["confidence_min"]), 3) if stats.get("confidence_min") is not None else None,
            "low_confidence_threshold": effective_threshold,
            "low_confidence_pixel_pct": round(float(stats.get("low_confidence_mean", 0) or 0) * 100, 1),
        }
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Dynamic World confidence stats failed: {e}")
        return {"mean_confidence": None, "min_confidence": None, "low_confidence_threshold": effective_threshold, "low_confidence_pixel_pct": None}


# Dynamic World's first image is 2015-06-27 (per GOOGLE/DYNAMICWORLD/V1 catalog
# docs) - a full "2015" Jan-Dec request silently only reflects ~6 months of
# real data. Audit finding: "DW partial-year (2015) / current-year YTD" had no
# user-facing note at all before this.
DW_COLLECTION_START_DATE = "2015-06-27"


# Below this many images in a full-year (or longer) window, a low count is
# more likely to reflect a gap in Dynamic World's own near-real-time
# ingestion pipeline (it runs on Google's infrastructure, not this platform's)
# than genuine cloud cover for the whole period - worth flagging as a
# possibility rather than silently presenting a sparse composite as routine.
_DW_SPARSE_IMAGE_COUNT_THRESHOLD = 5


def _dw_coverage_note(start_date: str, end_date_display: str, image_count: int | None = None) -> str | None:
    """User-facing note when the requested Dynamic World window only
    partially overlaps real image coverage - either it starts before the
    collection's first image (2015-06-27), it extends past today (current-
    year/YTD requests: the "missing" months simply have no images yet, not an
    error), or - audit finding "DW ingestion outage concern" - the collection
    returned unusually few images for a period that should have plenty,
    which may reflect a delay/gap in Google's own DW ingestion pipeline
    rather than genuine cloud cover. Best-effort: returns None on any parse
    failure rather than blocking the response."""
    try:
        req_start = date.fromisoformat(start_date)
        req_end = date.fromisoformat(end_date_display)
    except ValueError:
        return None
    today = datetime.now(UTC).date()
    notes = []
    collection_start = date.fromisoformat(DW_COLLECTION_START_DATE)
    is_partial_start = req_start < collection_start
    is_ytd = req_end > today
    if is_partial_start:
        notes.append(f"Dynamic World baru tersedia sejak {DW_COLLECTION_START_DATE} - periode sebelum tanggal itu tidak punya citra.")
    if is_ytd:
        notes.append(f"Periode mencakup tanggal setelah hari ini ({today.isoformat()}) - ini data tahun berjalan (year-to-date), belum satu tahun penuh.")
    if (
        image_count is not None
        and image_count < _DW_SPARSE_IMAGE_COUNT_THRESHOLD
        and not is_partial_start
        and not is_ytd
        and (req_end - req_start).days > 60
    ):
        notes.append(
            f"Hanya {image_count} citra ditemukan untuk periode ini - kemungkinan ada celah pada pipeline ingesti "
            "Dynamic World (near-real-time, dikelola Google, di luar kendali platform ini), bukan semata tutupan awan."
        )
    return " ".join(notes) if notes else None


def _reyear_date(date_str: str, year: int) -> str:
    """Swap only the year portion of an ISO date, keeping month/day - used to
    reapply a "Mode Tanggal Analisis: Tanggal" day-window (e.g. 01-01 to
    07-31) picked once in the UI to whichever from_year/to_year is actually
    being queried in a multi-year comparison (change-map/hotspots) - the
    literal picked year in the date string itself is never the right year
    for anything except the single-year `analyze_landcover` case."""
    d = date.fromisoformat(date_str)
    return date(year, d.month, d.day).isoformat()


def _exclusive_end_date(date_str: str) -> str:
    """Earth Engine filterDate excludes the end date; UI end dates are inclusive."""
    return (date.fromisoformat(date_str) + timedelta(days=1)).isoformat()


def _load_landcover_image(
    dataset: str,
    year: int,
    aoi,
    start_month: int = 1,
    end_month: int = 12,
    dw_probability_threshold: float | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    include_diagnostics: bool = True,
    statistics_scale: int | None = None,
):
    """Return a single class-label image and effective metadata for a LULC dataset.

    Args:
        dw_probability_threshold: If set (0-1), mask Dynamic World pixels whose max
            probability across all 9 bands is below the threshold.
        start_date/end_date: explicit day-level ISO date override ("Mode Tanggal
            Analisis: Tanggal" in the frontend), takes precedence over
            start_month/end_month when both given. Only meaningful for
            Dynamic_World, the only near-real-time product in this catalog -
            every other dataset below is an annual composite and always uses
            the full `effective_year` regardless of start_month/end_month/
            start_date/end_date (matches how they already ignored
            start_month/end_month before this parameter existed).
    """
    requested_year = int(year)
    effective_year = clamp_landcover_year(dataset, requested_year)
    display_end_date = None
    if start_date and end_date:
        dw_start_date, dw_end_date = start_date, _exclusive_end_date(end_date)
        display_end_date = end_date
    else:
        dw_start_date, dw_end_date = build_date_range(effective_year, start_month, end_month)

    if dataset == "Dynamic_World" or dataset in _GEOSAVE_DYNAMIC_WORLD_DATASETS:
        dw = (
            ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1")
            .filterDate(dw_start_date, dw_end_date)
            .filterBounds(aoi)
        )
        _dw_size = dw.size().getInfo()
        if _dw_size == 0:
            raise ValueError(f"No Sentinel-2 land-cover data found for {effective_year} ({dw_start_date}-{dw_end_date})")
        label_mode = dw.select("label").reduce(ee.Reducer.mode()).rename("landcover")
        label_mode = mask_indonesia_snow_ice(label_mode)
        if dw_probability_threshold is not None and 0 <= dw_probability_threshold <= 1:
            max_prob = _dw_class_confidence(dw, label_mode)
            confidence_mask = max_prob.gte(dw_probability_threshold)
            label_mode = label_mode.updateMask(confidence_mask)
        image = label_mode.clip(aoi)
        dataset_name = (
            "GeoSave Copernicus Sentinel-2 Land Cover"
            if dataset in _GEOSAVE_DYNAMIC_WORLD_DATASETS
            else "Dynamic World"
        )
        provider_type = (
            "geosave_cdse_stac"
            if dataset in _GEOSAVE_DYNAMIC_WORLD_DATASETS
            else "gee_near_real_time"
        )
        return image, {
            "dataset": dataset,
            "dataset_name": dataset_name,
            "requested_year": requested_year,
            "year": effective_year,
            "date_range": {"start": dw_start_date, "end": display_end_date or dw_end_date},
            "provider_type": provider_type,
            "source_kind": "geosave_cdse_stac" if dataset in _GEOSAVE_DYNAMIC_WORLD_DATASETS else "gee",
            "classification_backend": "Dynamic_World",
            "regional_class_rule": indonesia_snow_ice_note(),
            "dw_probability_threshold": dw_probability_threshold,
            "confidence": _dw_confidence_stats(dw, aoi, statistics_scale or LAND_COVER_NATIVE_SCALE.get(dataset, 30), dw_probability_threshold) if include_diagnostics else None,
            "coverage_note": _dw_coverage_note(dw_start_date, display_end_date or dw_end_date, _dw_size),
        }

    if dataset == "ESA_WorldCover":
        esa_threshold = _ESA_THRESHOLD_YEAR
        esa_year = effective_year
        col_id = "ESA/WorldCover/v200" if esa_year >= esa_threshold else "ESA/WorldCover/v100"
        image = ee.ImageCollection(col_id).first().select("Map").clip(aoi).rename("landcover")
        return image, {
            "dataset": dataset,
            "dataset_name": f"ESA WorldCover v{200 if esa_year >= esa_threshold else 100}",
            "collection_version": "v200" if esa_year >= esa_threshold else "v100",
            "requested_year": requested_year,
            "year": esa_year,
            "date_range": {"start": f"{esa_year}-01-01", "end": f"{esa_year}-12-31"},
        }

    if dataset == "ESRI_LandCover":
        esri_year = effective_year
        col_id = _ESRI_COLLECTION_ID
        esri_col = ee.ImageCollection(col_id).filterDate(f"{esri_year}-01-01", f"{esri_year}-12-31").filterBounds(aoi)
        if esri_col.size().getInfo() == 0:
            esri_col = ee.ImageCollection(col_id).filterDate(f"{esri_year}-01-01", f"{esri_year}-12-31")
        image = esri_col.mosaic().clip(aoi).rename("landcover")
        fallback_reason = None
        if requested_year != esri_year:
            fallback_reason = f"Latest annual Esri LULC available is {esri_year}; annual product for {requested_year} not yet released."
        return image, {
            "dataset": dataset,
            "dataset_name": "ESRI 10m Land Cover",
            "requested_year": requested_year,
            "year": esri_year,
            "date_range": {"start": f"{esri_year}-01-01", "end": f"{esri_year}-12-31"},
            "fallback_reason": fallback_reason,
        }

    if dataset == "MODIS_LandCover":
        modis_year = effective_year
        modis_col = ee.ImageCollection("MODIS/061/MCD12Q1").filterDate(f"{modis_year}-01-01", f"{modis_year}-12-31")
        if modis_col.size().getInfo() == 0:
            modis_col = ee.ImageCollection("MODIS/061/MCD12Q1").limit(1, "system:time_start", False)
        image = modis_col.first().select("LC_Type1").clip(aoi).rename("landcover")
        return image, {
            "dataset": dataset,
            "dataset_name": "MODIS MCD12Q1 IGBP",
            "requested_year": requested_year,
            "year": modis_year,
            "date_range": {"start": f"{modis_year}-01-01", "end": f"{modis_year}-12-31"},
        }

    if dataset == "Copernicus_LandCover":
        cop_year = effective_year
        cop_col = ee.ImageCollection("COPERNICUS/Landcover/100m/Proba-V-C3/Global").filterDate(f"{cop_year}-01-01", f"{cop_year}-12-31")
        if cop_col.size().getInfo() == 0:
            cop_col = ee.ImageCollection("COPERNICUS/Landcover/100m/Proba-V-C3/Global").limit(1, "system:time_start", False)
        image = cop_col.first().select("discrete_classification").clip(aoi).rename("landcover")
        return image, {
            "dataset": dataset,
            "dataset_name": "Copernicus Global Land Cover 100m",
            "requested_year": requested_year,
            "year": cop_year,
            "date_range": {"start": f"{cop_year}-01-01", "end": f"{cop_year}-12-31"},
        }

    if dataset == "GLC_FCS30D":
        if effective_year >= 2000:
            band_name = f"b{effective_year - 1999}"
            collection_id = "projects/sat-io/open-datasets/GLC-FCS30D/annual"
        else:
            band_name = {1985: "b1", 1990: "b2", 1995: "b3"}[effective_year]
            collection_id = "projects/sat-io/open-datasets/GLC-FCS30D/five-years-map"

        image = (
            ee.ImageCollection(collection_id)
            .select(band_name)
            .mosaic()
            .clip(aoi)
            .rename("landcover")
        )
        return image, {
            "dataset": dataset,
            "dataset_name": "GLC_FCS30D",
            "requested_year": requested_year,
            "year": effective_year,
            "date_range": {"start": f"{effective_year}-01-01", "end": f"{effective_year}-12-31"},
            "band": band_name,
            "collection_id": collection_id,
        }

    if dataset == "C3S_LandCover":
        c3s_year = effective_year
        c3s_col = ee.ImageCollection("projects/sat-io/open-datasets/ESA/C3S-LC-L4-LCCS").filterDate(
            f"{c3s_year}-01-01", f"{c3s_year}-12-31"
        )
        if c3s_col.size().getInfo() == 0:
            c3s_col = ee.ImageCollection("projects/sat-io/open-datasets/ESA/C3S-LC-L4-LCCS").filter(
                ee.Filter.calendarRange(c3s_year, c3s_year, "year")
            )
        if c3s_col.size().getInfo() == 0:
            c3s_col = ee.ImageCollection("projects/sat-io/open-datasets/ESA/C3S-LC-L4-LCCS").limit(1, "system:time_start", False)
        image = c3s_col.first().select("b1").clip(aoi).rename("landcover")
        return image, {
            "dataset": dataset,
            "dataset_name": "C3S Land Cover",
            "requested_year": requested_year,
            "year": c3s_year,
            "date_range": {"start": f"{c3s_year}-01-01", "end": f"{c3s_year}-12-31"},
            "collection_id": "projects/sat-io/open-datasets/ESA/C3S-LC-L4-LCCS",
        }

    if dataset == "JAXA_FNF":
        fnf_year = effective_year
        fnf_col = ee.ImageCollection("JAXA/ALOS/PALSAR/YEARLY/FNF").filterDate(f"{fnf_year}-01-01", f"{fnf_year}-12-31")
        if fnf_col.size().getInfo() == 0:
            fnf_col = ee.ImageCollection("JAXA/ALOS/PALSAR/YEARLY/FNF").limit(1, "system:time_start", False)
        image = fnf_col.first().select("fnf").clip(aoi).rename("landcover")
        return image, {
            "dataset": dataset,
            "dataset_name": "JAXA ALOS Forest/Non-Forest",
            "requested_year": requested_year,
            "year": fnf_year,
            "date_range": {"start": f"{fnf_year}-01-01", "end": f"{fnf_year}-12-31"},
        }

    if dataset == "JAXA_FNF4":
        fnf_year = effective_year
        fnf_col = ee.ImageCollection("JAXA/ALOS/PALSAR/YEARLY/FNF4").filterDate(f"{fnf_year}-01-01", f"{fnf_year}-12-31")
        if fnf_col.size().getInfo() == 0:
            fnf_col = ee.ImageCollection("JAXA/ALOS/PALSAR/YEARLY/FNF4").limit(1, "system:time_start", False)
        image = fnf_col.first().select("fnf").clip(aoi).rename("landcover")
        return image, {
            "dataset": dataset,
            "dataset_name": "JAXA PALSAR Forest/Non-Forest 4-class",
            "requested_year": requested_year,
            "year": fnf_year,
            "date_range": {"start": f"{fnf_year}-01-01", "end": f"{fnf_year}-12-31"},
        }

    if dataset in {"MapBiomas_Indonesia", "GeoSave_MapBiomas_Indonesia"}:
        image = ee.Image(MAPBIOMAS_41_ASSET).select(f"classification_{effective_year}").rename("landcover").clip(aoi)
        return image, {
            "dataset": dataset, "dataset_name": LAND_COVER_DATASET_OPTIONS[dataset]["name"],
            "requested_year": requested_year, "year": effective_year,
            "date_range": {"start": f"{effective_year}-01-01", "end": f"{effective_year}-12-31"},
            "source_uri": MAPBIOMAS_41_ASSET, "classification_backend": "MapBiomas_Indonesia",
            "collection_version": "4.1", "class_schema": "MAPBIOMAS_INDONESIA_41_13",
        }

    # ── New provider types ──────────────────────────────────────────────

    if dataset == "JRC_TMF":
        band_name = f"Dec{effective_year}"
        image = (
            ee.ImageCollection("JRC/TMF/v1_2022/AnnualChanges")
            .select(band_name)
            .mosaic()
            .clip(aoi)
            .rename("landcover")
        )
        return image, {
            "dataset": dataset,
            "dataset_name": "JRC Tropical Moist Forest Annual Changes",
            "requested_year": requested_year,
            "year": effective_year,
            "date_range": {"start": f"{effective_year}-01-01", "end": f"{effective_year}-12-31"},
            "provider_type": "gee_official",
        }

    if dataset == "FROM_GLC10":
        image = (
            ee.Image("Tsinghua/FROM-GLC10/2017V01")
            .select("b1")
            .clip(aoi)
            .rename("landcover")
        )
        return image, {
            "dataset": dataset,
            "dataset_name": "Tsinghua FROM-GLC 10m Land Cover 2017",
            "requested_year": requested_year,
            "year": effective_year,  # always 2017 via clamp_landcover_year
            "date_range": {"start": "2017-01-01", "end": "2017-12-31"},
            "provider_type": "gee_official",
        }

    if dataset == "GLAD_GLCLUC":
        uri, glcluc_meta = glad_glcluc_geotiff_uri(requested_year)
        glcluc_year = glcluc_meta["year"]
        try:
            image = ee.Image.loadGeoTIFF(uri).select(0).clip(aoi).rename("landcover")
        except Exception as load_err:
            raise ValueError(
                f"GLAD_GLCLUC: ee.Image.loadGeoTIFF failed for URI '{uri}'. "
                f"Verify GCS path is a public COG. Original error: {load_err}"
            ) from load_err
        return image, {
            "dataset": dataset,
            "dataset_name": "GLAD Annual Global Land Use/Land Cover",
            "requested_year": requested_year,
            "year": glcluc_year,
            "date_range": {"start": f"{glcluc_year}-01-01", "end": f"{glcluc_year}-12-31"},
            "provider_type": "cloud_geotiff",
            "source_uri": uri,
        }

    raise ValueError(f"Unknown dataset: {dataset}")


def get_landcover_image(
    dataset: str, year: int, aoi, start_month: int = 1, end_month: int = 12,
    dw_probability_threshold: float | None = None, start_date: str | None = None,
    end_date: str | None = None, include_diagnostics: bool = True,
    statistics_scale: int | None = None, expected_release_pin: dict | None = None,
):
    """One categorical image contract for datasets, classifiers, and model assets."""
    from app.services.landcover_model_service import MODEL_KEYS, get_model_image, refresh_model_catalog

    if dataset in MODEL_KEYS:
        refresh_model_catalog()
    if dataset not in LAND_COVER_DATASET_OPTIONS:
        raise AnalysisError(f"Dataset land cover '{dataset}' tidak ditemukan.", 404)
    info = LAND_COVER_DATASET_OPTIONS[dataset]
    if info.get("available") is False:
        raise AnalysisError(info.get("availability_reason", "Model belum dikonfigurasi."), 409)
    if dw_probability_threshold is not None and not 0 <= float(dw_probability_threshold) <= 1:
        raise AnalysisError("Ambang confidence harus 0–1.", 400)
    if dataset in MODEL_KEYS:
        if start_date and end_date:
            start, end = start_date, _exclusive_end_date(end_date)
        else:
            start, end = build_date_range(int(year), start_month, end_month)
        image, metadata = get_model_image(dataset, int(year), aoi, start, end, dw_probability_threshold,
                                           expected_release_pin=expected_release_pin)
    else:
        analysis_dataset = info.get("analysis_dataset", dataset)
        image, metadata = _load_landcover_image(
            analysis_dataset, year, aoi, start_month, end_month,
            dw_probability_threshold, start_date, end_date, include_diagnostics,
            **({"statistics_scale": statistics_scale} if statistics_scale is not None else {}),
        )
        metadata = {**metadata, "dataset": dataset}
        if analysis_dataset != dataset:
            metadata.update({"dataset_name": info["name"], "analysis_source": analysis_dataset, "provider_type": "gee_public_asset", "source_kind": "gee"})
    metadata.setdefault("collection_version", info.get("collection_version", info.get("gee_id", dataset)))
    metadata.setdefault("class_schema", info.get("class_schema", dataset))
    metadata.setdefault("provider_type", info.get("provider_type"))
    metadata.setdefault("coverage", info.get("coverage", "Global"))
    metadata["native_scale"] = LAND_COVER_NATIVE_SCALE.get(dataset, 30)
    metadata["temporal_resolution"] = "period" if info.get("monthly") else "annual"
    if int(metadata["year"]) != int(year):
        metadata["fallback_reason"] = f"Tahun {year} tidak tersedia; peta yang ditampilkan berasal dari {metadata['year']}."
    codes = [int(code) for code in LAND_COVER_LEGENDS[dataset] if int(code) not in info.get("nodata_classes", [])]
    valid = image.remap(codes, [1] * len(codes), 0)
    return image.updateMask(valid).rename("landcover"), metadata


def _comparison_grid(from_image, to_image, from_meta: dict, to_meta: dict, scale: int, include_improbable_classes: bool = False, *, force_grid: bool = True):
    if (from_meta.get("year"), from_meta.get("date_range")) == (to_meta.get("year"), to_meta.get("date_range")):
        raise AnalysisError("Dua periode memakai raster tahun efektif yang sama. Pilih dua tahun/periode yang tersedia dan berbeda.", 422)
    for field in ("class_schema", "model_version", "collection_version"):
        if from_meta.get(field) != to_meta.get(field):
            raise AnalysisError(f"Versi/schema model berbeda ({field}); gunakan satu versi model untuk kedua periode.", 422)
    projection = ee.Projection(LC_EQUAL_AREA_CRS).atScale(scale)
    before = from_image.toInt32()
    after = to_image.toInt32()
    if force_grid:
        before = before.reproject(projection)
        after = after.reproject(projection)
    else:
        # A map tile at low zoom spans a very large area. Forcing all temporal
        # inputs onto the statistics grid here exhausts EE's tile memory.
        # Keep a common default grid while allowing the map pyramid to select
        # an appropriate display scale. Statistics keep the forced grid.
        before = before.setDefaultProjection(projection)
        after = after.setDefaultProjection(projection)
    codes = [int(code) for code, value in LAND_COVER_LEGENDS[from_meta["dataset"]].items() if not should_skip_lulc_class(value["label"], include_improbable_classes)]
    before = before.updateMask(before.remap(codes, [1] * len(codes), 0))
    after = after.updateMask(after.remap(codes, [1] * len(codes), 0))
    valid = before.mask().And(after.mask())
    return before.updateMask(valid), after.updateMask(valid)


def summarize_landcover_classes(dataset: str, image, aoi, lc_scale: int, include_improbable_classes: bool = False, band_name=None):
    settings = get_settings()
    lc_scale = max(int(lc_scale), LAND_COVER_NATIVE_SCALE.get(dataset, int(lc_scale)))
    class_band = image.select(band_name) if band_name else image.select(0)
    class_band = class_band.rename("class").toInt16()
    area_image = ee.Image.pixelArea().divide(10000).rename("area_ha").updateMask(class_band.mask())
    grouped = area_image.addBands(class_band).reduceRegion(
        reducer=ee.Reducer.sum().group(groupField=1, groupName="class_value"),
        geometry=aoi,
        scale=lc_scale,
        maxPixels=int(settings.max_pixels),
        crs=LC_EQUAL_AREA_CRS,
        bestEffort=False,
        tileScale=4,
    ).getInfo()

    classes = {}
    valid_items = []
    for item in (grouped or {}).get("groups", []):
        class_val = item.get("class_value")
        area_ha = float(item.get("sum", 0) or 0)
        class_key = str(int(float(class_val)))
        if class_key in LAND_COVER_LEGENDS[dataset]:
            label = LAND_COVER_LEGENDS[dataset][class_key]["label"]
            if should_skip_lulc_class(label, include_improbable_classes):
                continue
            valid_items.append((class_key, label, area_ha))

    total_area_ha = sum(area_ha for _, _, area_ha in valid_items)
    if not total_area_ha:
        return None

    for class_key, label, area_ha in valid_items:
        classes[label] = {
            "area": round(area_ha, 2),
            "percentage": round(area_ha / total_area_ha * 100, 1),
            "color": LAND_COVER_LEGENDS[dataset][class_key]["color"],
            "pixel_count": round(area_ha * 10000 / (lc_scale ** 2)),
            "class_value": int(class_key),
        }

    return classes, round(total_area_ha, 2), lc_scale


def landcover_visual_image(dataset: str, image):
    legend = LAND_COVER_LEGENDS.get(dataset)
    if not legend:
        return image, LAND_COVER_VIS.get(dataset, {"min": 0, "max": 255})

    class_values = [int(value) for value in legend]
    palette = [legend[str(value)]["color"].replace("#", "") for value in class_values]
    visual_values = list(range(len(class_values)))
    visual = image.select(0).remap(class_values, visual_values).rename("landcover_visual")
    return visual, {"min": 0, "max": max(len(class_values) - 1, 0), "palette": palette}


# Edge pixels of a 10 m grid on a ~500 ha AOI account for roughly 1% of its
# area; a larger gap means part of the AOI has no valid class (UAT PK-05).
LANDCOVER_AREA_TOLERANCE_PCT = 2.0


def landcover_area_reconciliation(aoi_area_m2: float, classified_area_ha: float) -> dict:
    """Compare the classified total with the AOI so unclassified area is reported, not hidden (DC-03)."""
    aoi_area_ha = float(aoi_area_m2) / 10000
    if aoi_area_ha <= 0:
        return {}
    difference_ha = aoi_area_ha - float(classified_area_ha)
    difference_pct = difference_ha / aoi_area_ha * 100
    return {
        "aoi_area_ha": round(aoi_area_ha, 2),
        "unclassified_area_ha": round(difference_ha, 2),
        "unclassified_area_pct": round(difference_pct, 1),
        "classified_coverage_pct": round(float(classified_area_ha) / aoi_area_ha * 100, 1),
        "area_tolerance_pct": LANDCOVER_AREA_TOLERANCE_PCT,
        "area_within_tolerance": abs(difference_pct) <= LANDCOVER_AREA_TOLERANCE_PCT,
        "percentage_basis": "classified_area",
    }


def summarize_landcover_image(dataset: str, image, aoi, lc_scale: int, metadata: dict, include_improbable_classes: bool = False):
    summary = summarize_landcover_classes(dataset, image, aoi, lc_scale, include_improbable_classes)
    if not summary:
        return None

    classes, total_area_ha, lc_scale = summary

    visual_image, visual_params = landcover_visual_image(dataset, image)
    # Keep the rendered tile clipped to the requested AOI after remapping the
    # categorical class values. This makes the display mask explicit instead
    # of relying on an upstream image operation to carry its geometry mask
    # through Earth Engine's visualization pipeline.
    tile = get_tile_url(visual_image.clip(aoi), visual_params, metadata["dataset_name"])
    return {
        "classes": classes,
        "tile_url": tile["tile_url"] if tile else None,
        "total_area_ha": total_area_ha,
        "resolution": f"{lc_scale}m",
        "requested_year": metadata.get("requested_year"),
        "year": metadata["year"],
        "dataset_name": metadata["dataset_name"],
        "date_range": metadata.get("date_range"),
        "provider_type": metadata.get("provider_type"),
        "source_kind": metadata.get("source_kind"),
        "classification_backend": metadata.get("classification_backend"),
        "source_uri": metadata.get("source_uri"),
        "analysis_source": metadata.get("analysis_source"),
        "geosave": metadata.get("geosave"),
        "fallback_reason": metadata.get("fallback_reason"),
        "collection_version": metadata.get("collection_version"),
        "class_schema": metadata.get("class_schema"),
        "model_version": metadata.get("model_version"),
        "temporal_resolution": metadata.get("temporal_resolution"),
        "native_scale": metadata.get("native_scale"),
        "quality_note": metadata.get("quality_note"),
        "training_sample_count": metadata.get("training_sample_count"),
        "trained_class_codes": metadata.get("trained_class_codes"),
        "missing_training_classes": metadata.get("missing_training_classes"),
        "validation_kind": metadata.get("validation_kind"),
        "confidence_available": metadata.get("confidence_available", False),
        "confidence_calibrated": metadata.get("confidence_calibrated"),
    }


# ─────────────────────────────────────────────
# Route-body logic
# ─────────────────────────────────────────────

def analyze_landcover(data: dict) -> dict:
    if not data or not data.get("aoi"):
        raise AnalysisError("AOI diperlukan untuk analisis land cover.", 400)
    from app.services.landcover_model_service import refresh_model_catalog
    refresh_model_catalog()
    datasets = data.get("datasets", ["Dynamic_World"])
    if not isinstance(datasets, list) or not 1 <= len(datasets) <= 12:
        raise AnalysisError("Pilih 1–12 dataset land cover.", 400)
    aoi = create_geometry_from_payload(data["aoi"])
    area_m2 = float(aoi.area(maxError=100).getInfo())
    start, end = data.get("start_date"), data.get("end_date")
    year = int(data.get("year", datetime.now(UTC).year))
    if start and end:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if first > last:
            raise AnalysisError("Tanggal awal harus sebelum tanggal akhir.", 400)
        year = first.year
    start_month, end_month = int(data.get("start_month", 1)), int(data.get("end_month", 12))
    if not 1 <= start_month <= end_month <= 12:
        raise AnalysisError("Rentang bulan tidak valid.", 400)
    results, failures = {}, []
    for dataset in dict.fromkeys(datasets):
        try:
            info = LAND_COVER_DATASET_OPTIONS.get(dataset)
            if info is None:
                raise AnalysisError(f"Dataset '{dataset}' tidak tersedia.", 400)
            if info.get("provider_type", "").startswith("arcgis") and not info.get("analysis_dataset"):
                results[dataset] = compute_arcgis_landcover_summary(dataset, info, data["aoi"], year)
                continue
            native_scale = LAND_COVER_NATIVE_SCALE.get(dataset, 30)
            requested_scale = max(int(data.get("scale", native_scale)), native_scale)
            scale = landcover_statistics_scale(area_m2, requested_scale, int(get_settings().max_pixels))
            image, metadata = get_landcover_image(
                dataset, year, aoi, start_month, end_month,
                dw_probability_threshold=data.get("confidence_threshold", data.get("dw_probability_threshold")),
                start_date=start, end_date=end,
                statistics_scale=scale,
                expected_release_pin=data.get("_server_model_pin"),
            )
            if scale > requested_scale:
                note = f"Statistik AOI besar dihitung pada grid {scale} m; peta tetap memakai resolusi sumber {native_scale} m."
                metadata["quality_note"] = " ".join(filter(None, [metadata.get("quality_note"), note]))
            summary = summarize_landcover_image(dataset, image, aoi, scale, metadata, bool(data.get("include_improbable_classes", False)))
            if not summary:
                raise AnalysisError("Tidak ada piksel kelas valid pada AOI/periode.", 404)
            summary.update(landcover_area_reconciliation(area_m2, summary["total_area_ha"]))
            if dataset == "Dynamic_World":
                summary.update({"confidence": metadata.get("confidence"), "coverage_note": metadata.get("coverage_note"), "dw_probability_threshold": metadata.get("dw_probability_threshold")})
                mode = data.get("dw_mode", "mode")
                if mode in {"probability", "hillshade"}:
                    period = metadata["date_range"]
                    dw = ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1").filterBounds(aoi).filterDate(period["start"], _exclusive_end_date(period["end"]))
                    confidence = _dw_class_confidence(dw, image).updateMask(image.mask()).clip(aoi)
                    if mode == "probability":
                        tile = get_tile_url(confidence, {"min": 0, "max": 1, "palette": ["ffffff", "228b22"]}, "Dynamic World confidence")
                    else:
                        visual, params = landcover_visual_image(dataset, image)
                        shade = ee.Terrain.hillshade(confidence.multiply(100)).divide(255)
                        shaded = visual.visualize(**params).divide(255).multiply(shade).clip(aoi)
                        tile = get_tile_url(shaded, {"min": 0, "max": 0.6}, "Dynamic World hillshade")
                    if tile:
                        summary["tile_url"] = tile["tile_url"]
            results[dataset] = summary
        except AnalysisError as exc:
            failures.append(exc)
            results[dataset] = {"error": public_analysis_error(exc), "available": False}
        except Exception as exc:
            logger.warning("Land cover dataset %s failed (%s)", dataset, type(exc).__name__)
            failures.append(AnalysisError("Layanan raster gagal memproses dataset; coba kecilkan AOI atau periksa konfigurasi sumber.", 502))
            results[dataset] = {"error": "Layanan raster gagal memproses dataset. Coba lagi."}
    if not any("classes" in entry for entry in results.values()):
        raise failures[0] if failures else AnalysisError("Tidak ada dataset berhasil diproses.", 404)
    return results


def analyze_landcover_transition(data: dict) -> dict:
    if not data:
        raise AnalysisError("Body JSON kosong atau tidak valid", 400)
    if not data.get("aoi"):
        raise AnalysisError("aoi is required", 400)

    settings = get_settings()
    dataset = str(data.get("dataset", "Dynamic_World")).strip()
    if dataset not in LAND_COVER_LEGENDS:
        raise AnalysisError(f"Unknown dataset: {dataset}", 400)

    ds_opts = LAND_COVER_DATASET_OPTIONS.get(dataset, {})
    if not ds_opts.get("supports_transition", True):
        raise AnalysisError(
            f"Dataset '{dataset}' tidak mendukung analisis transisi.",
            400,
            extra={"dataset": dataset, "supports_transition": False},
        )

    start_year = int(data.get("from_year", data.get("start_year", data.get("year", datetime.now(UTC).year - 1))))
    end_year = int(data.get("to_year", data.get("end_year", data.get("year", datetime.now(UTC).year))))
    if start_year >= end_year:
        raise AnalysisError("start_year harus lebih kecil dari end_year", 400)

    start_month = int(data.get("start_month", 1))
    end_month = int(data.get("end_month", 12))
    dw_probability_threshold = data.get("dw_probability_threshold")
    if dw_probability_threshold is not None:
        dw_probability_threshold = float(dw_probability_threshold)
    lc_scale = int(data.get("scale", LAND_COVER_NATIVE_SCALE.get(dataset, settings.default_landcover_scale)))
    lc_scale = max(lc_scale, LAND_COVER_NATIVE_SCALE.get(dataset, lc_scale))
    include_improbable_classes = bool(data.get("include_improbable_classes", False))
    if not (1 <= start_month <= 12 and 1 <= end_month <= 12 and start_month <= end_month):
        raise AnalysisError("Rentang bulan tidak valid", 400)

    aoi = create_geometry_from_payload(data["aoi"])
    years = sorted(set(int(year) for year in data.get("years", [start_year, end_year] if "from_year" in data else list(range(start_year, end_year + 1)))))
    lc_scale = landcover_statistics_scale(float(aoi.area(maxError=100).getInfo()), lc_scale, int(settings.max_pixels))
    if not 2 <= len(years) <= 50:
        raise AnalysisError("Pilih 2–50 tahun berbeda untuk transisi.", 400)
    images = {}
    metadata = {}

    for year in years:
        prefix = "from" if year == years[0] else "to" if year == years[-1] else None
        image, meta = get_landcover_image(
            dataset, year, aoi, start_month, end_month,
            dw_probability_threshold=data.get("confidence_threshold", dw_probability_threshold),
            start_date=data.get(f"{prefix}_start_date") if prefix else None,
            end_date=data.get(f"{prefix}_end_date") if prefix else None,
            include_diagnostics=False,
            expected_release_pin=data.get("_server_model_pin"),
        )
        images[year] = image
        metadata[year] = meta

    pairs = []
    legend = LAND_COVER_LEGENDS[dataset]
    class_totals: dict = {}
    for prev_year, next_year in itertools.pairwise(years):
        before, after = _comparison_grid(images[prev_year], images[next_year], metadata[prev_year], metadata[next_year], lc_scale, include_improbable_classes)
        transition_image = before.multiply(1000).add(after).rename("transition")
        area_by_transition = (
            ee.Image.pixelArea().divide(10000).rename("area_ha")
            .addBands(transition_image)
        )
        grouped = area_by_transition.reduceRegion(
            reducer=ee.Reducer.sum().group(groupField=1, groupName="transition"),
            geometry=aoi,
            scale=lc_scale,
            maxPixels=int(settings.max_pixels),
            crs=LC_EQUAL_AREA_CRS,
            bestEffort=False,
            tileScale=4,
        ).getInfo()

        raw_groups = grouped.get("groups", []) if grouped else []
        flows = []
        total_area = 0.0
        changed_area = 0.0
        stable_area = 0.0

        for item in raw_groups:
            transition_key = item.get("transition")
            code = int(float(transition_key))
            from_class = str(code // 1000)
            to_class = str(code % 1000)
            if from_class not in legend or to_class not in legend:
                continue

            from_label = legend[from_class]["label"]
            to_label = legend[to_class]["label"]
            if (
                should_skip_lulc_class(from_label, include_improbable_classes)
                or should_skip_lulc_class(to_label, include_improbable_classes)
            ):
                continue

            area_ha = float(item.get("sum", 0) or 0)
            total_area += area_ha
            if from_class == to_class:
                stable_area += area_ha
            else:
                changed_area += area_ha

            class_totals.setdefault(from_label, {"loss": 0, "gain": 0, "color": legend[from_class]["color"]})
            class_totals.setdefault(to_label, {"loss": 0, "gain": 0, "color": legend[to_class]["color"]})
            if from_class != to_class:
                class_totals[from_label]["loss"] += area_ha
                class_totals[to_label]["gain"] += area_ha

            flows.append({
                "from": from_label,
                "to": to_label,
                "from_class": int(from_class),
                "to_class": int(to_class),
                "area": round(area_ha, 2),
                "percentage": 0,
                "pixel_count": round(area_ha * 10000 / (lc_scale ** 2)),
                "from_color": legend[from_class]["color"],
                "to_color": legend[to_class]["color"],
                "changed": from_class != to_class,
            })

        for flow in flows:
            flow["percentage"] = round((flow["area"] / total_area) * 100, 2) if total_area else 0
        flows.sort(key=lambda item: item["area"], reverse=True)

        if total_area <= 0:
            raise AnalysisError("Tidak ada piksel valid bersama pada kedua periode.", 422)
        pairs.append({
            "from_year": prev_year,
            "to_year": next_year,
            "from_effective_year": metadata[prev_year]["year"],
            "to_effective_year": metadata[next_year]["year"],
            "flows": flows,
            "total_area_ha": round(total_area, 2),
            "changed_area_ha": round(changed_area, 2),
            "stable_area_ha": round(stable_area, 2),
            "changed_percentage": round((changed_area / total_area) * 100, 2) if total_area else 0,
            "stable_percentage": round((stable_area / total_area) * 100, 2) if total_area else 0,
        })

    net_changes = [
        {
            "class": label,
            "gain": round(values["gain"], 2),
            "loss": round(values["loss"], 2),
            "net": round(values["gain"] - values["loss"], 2),
            "color": values["color"],
        }
        for label, values in class_totals.items()
    ]
    net_changes.sort(key=lambda item: abs(item["net"]), reverse=True)

    return {
        "dataset": dataset,
        "dataset_name": metadata[years[0]]["dataset_name"],
        "requested_years": years,
        "effective_years": {str(year): metadata[year]["year"] for year in years},
        "resolution": f"{lc_scale}m",
        "month_range": {"start_month": start_month, "end_month": end_month},
        "pairs": pairs,
        "net_changes": net_changes,
        "method": "pixel_transition",
        "comparison_crs": "EPSG:6933",
        "collection_version": metadata[years[0]].get("collection_version"),
        "model_version": metadata[years[0]].get("model_version"),
        "class_schema": metadata[years[0]].get("class_schema"),
        "source_metadata": metadata,
    }


def analyze_landcover_change_map(data: dict) -> dict:
    if not data.get("aoi"):
        raise AnalysisError("aoi is required", 400)

    settings = get_settings()
    dataset = data.get("dataset", "Dynamic_World")
    if not isinstance(dataset, str) or dataset not in LAND_COVER_LEGENDS:
        raise AnalysisError(f"Unknown dataset: {dataset}", 400)

    ds_opts_cm = LAND_COVER_DATASET_OPTIONS.get(dataset, {})
    if not ds_opts_cm.get("supports_transition", True):
        raise AnalysisError(
            f"Dataset '{dataset}' tidak mendukung analisis perubahan peta.",
            400,
            extra={"dataset": dataset, "supports_transition": False},
        )

    try:
        from_year = int(data["from_year"])
        to_year = int(data["to_year"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AnalysisError("from_year dan to_year wajib berupa tahun yang valid.", 400) from exc
    start_month = int(data.get("start_month", 1))
    end_month = int(data.get("end_month", 12))
    dw_probability_threshold = data.get("dw_probability_threshold")
    if dw_probability_threshold is not None:
        dw_probability_threshold = float(dw_probability_threshold)
    lc_scale = max(
        int(data.get("scale", LAND_COVER_NATIVE_SCALE.get(dataset, settings.default_landcover_scale))),
        LAND_COVER_NATIVE_SCALE.get(dataset, int(data.get("scale", settings.default_landcover_scale))),
    )

    aoi = create_geometry_from_payload(data["aoi"])

    # "Mode Tanggal Analisis: Tanggal" - explicit day-level window (Dynamic
    # World only; other datasets ignore it and use the full from_year/to_year
    # regardless, same as get_landcover_image's month-range handling).
    lc_scale = landcover_statistics_scale(float(aoi.area(maxError=100).getInfo()), lc_scale, int(settings.max_pixels))
    from_start = data.get("from_start_date")
    from_end = data.get("from_end_date")
    to_start = data.get("to_start_date")
    to_end = data.get("to_end_date")
    explicit_start = data.get("start_date")
    explicit_end = data.get("end_date")
    if from_start and from_end and to_start and to_end:
        from_image, from_meta = get_landcover_image(
            dataset, from_year, aoi,
            start_date=from_start, end_date=from_end,
            dw_probability_threshold=dw_probability_threshold,
            include_diagnostics=False,
            expected_release_pin=data.get("_server_model_pin"),
        )
        to_image, to_meta = get_landcover_image(
            dataset, to_year, aoi,
            start_date=to_start, end_date=to_end,
            dw_probability_threshold=dw_probability_threshold,
            include_diagnostics=False,
            expected_release_pin=data.get("_server_model_pin"),
        )
    elif explicit_start and explicit_end:
        from_image, from_meta = get_landcover_image(
            dataset, from_year, aoi,
            start_date=_reyear_date(explicit_start, from_year), end_date=_reyear_date(explicit_end, from_year),
            dw_probability_threshold=dw_probability_threshold,
            include_diagnostics=False,
            expected_release_pin=data.get("_server_model_pin"),
        )
        to_image, to_meta = get_landcover_image(
            dataset, to_year, aoi,
            start_date=_reyear_date(explicit_start, to_year), end_date=_reyear_date(explicit_end, to_year),
            dw_probability_threshold=dw_probability_threshold,
            include_diagnostics=False,
            expected_release_pin=data.get("_server_model_pin"),
        )
    else:
        from_image, from_meta = get_landcover_image(
            dataset,
            from_year,
            aoi,
            start_month,
            end_month,
            dw_probability_threshold=dw_probability_threshold,
            include_diagnostics=False,
            expected_release_pin=data.get("_server_model_pin"),
        )
        to_image, to_meta = get_landcover_image(
            dataset,
            to_year,
            aoi,
            start_month,
            end_month,
            dw_probability_threshold=dw_probability_threshold,
            include_diagnostics=False,
            expected_release_pin=data.get("_server_model_pin"),
        )

    source_from, source_to = from_image, to_image
    from_image, to_image = _comparison_grid(from_image, to_image, from_meta, to_meta, lc_scale, bool(data.get("include_improbable_classes", False)))
    changed = from_image.neq(to_image).rename("changed").selfMask().clip(aoi)

    area_ha = ee.Image.pixelArea().divide(10000)
    valid_area = area_ha.rename("valid_area_ha").updateMask(from_image.mask().And(to_image.mask()))
    changed_area = area_ha.rename("changed_area_ha").updateMask(changed)
    area_stats = valid_area.addBands(changed_area).reduceRegion(
        reducer=ee.Reducer.sum(),
        geometry=aoi,
        scale=lc_scale,
        maxPixels=int(settings.max_pixels),
        crs=LC_EQUAL_AREA_CRS,
        bestEffort=False,
        tileScale=4,
    ).getInfo()

    display_from, display_to = _comparison_grid(
        source_from, source_to, from_meta, to_meta, lc_scale,
        bool(data.get("include_improbable_classes", False)), force_grid=False,
    )
    display_changed = display_from.neq(display_to).selfMask().clip(aoi)
    display_destination = display_to.updateMask(display_changed).clip(aoi)
    change_tile = get_tile_url(
        display_changed,
        {"min": 1, "max": 1, "palette": ["ff1744"]},
        "Changed area",
    )
    destination_image, destination_vis = landcover_visual_image(dataset, display_destination)
    from_image, from_vis = landcover_visual_image(dataset, display_from.clip(aoi))
    to_image, to_vis = landcover_visual_image(dataset, display_to.clip(aoi))
    destination_tile = get_tile_url(destination_image, destination_vis, "Changed pixels by destination class")
    from_tile = get_tile_url(from_image, from_vis, "Land cover from year")
    to_tile = get_tile_url(to_image, to_vis, "Land cover to year")

    total_ha = float((area_stats or {}).get("valid_area_ha", 0) or 0)
    changed_ha = float((area_stats or {}).get("changed_area_ha", 0) or 0)
    stable_ha = max(total_ha - changed_ha, 0.0)

    return {
        "dataset": dataset,
        "dataset_name": LAND_COVER_DATASET_OPTIONS.get(dataset, {}).get("name", dataset),
        "from_year": from_year,
        "to_year": to_year,
        "from_effective_year": from_meta.get("year"),
        "to_effective_year": to_meta.get("year"),
        "resolution": f"{lc_scale}m",
        "changed_tile_url": change_tile["tile_url"] if change_tile else None,
        "destination_tile_url": destination_tile["tile_url"] if destination_tile else None,
        "from_tile_url": from_tile["tile_url"] if from_tile else None,
        "to_tile_url": to_tile["tile_url"] if to_tile else None,
        "changed_area_ha": round(changed_ha, 2),
        "stable_area_ha": round(stable_ha, 2),
        "changed_percentage": round((changed_ha / total_ha) * 100, 2) if total_ha else 0,
        "stable_percentage": round((stable_ha / total_ha) * 100, 2) if total_ha else 0,
        "total_area_ha": round(total_ha, 2),
        "comparison_crs": "EPSG:6933",
        "source_metadata": {"from": from_meta, "to": to_meta},
    }


# Multiplier used to pack (from_class, to_class) into one integer band so
# ee.Image.reduceToVectors can connected-component-label by transition type
# in a single pass. 1000 is comfortably above every class code seen across
# LAND_COVER_LEGENDS (max observed ~220, e.g. GLC_FCS30D/MapBiomas raw codes).
_TRANSITION_CODE_MULTIPLIER = 1000


def identify_landcover_point(data: dict) -> dict:
    """Identify the class at a clicked point and its share of the AOI."""
    dataset = data.get("dataset")
    if not isinstance(dataset, str) or dataset not in LAND_COVER_LEGENDS:
        raise AnalysisError(f"Dataset land cover tidak didukung: {dataset}", 400)

    try:
        latitude = float(data["latitude"])
        longitude = float(data["longitude"])
        year = int(data["year"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AnalysisError("Koordinat dan tahun wajib diisi untuk identifikasi peta.", 400) from exc

    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        raise AnalysisError("Koordinat titik peta tidak valid.", 400)

    settings = get_settings()
    lc_scale = max(
        int(data.get("scale", LAND_COVER_NATIVE_SCALE.get(dataset, settings.default_landcover_scale))),
        LAND_COVER_NATIVE_SCALE.get(dataset, int(data.get("scale", settings.default_landcover_scale))),
    )
    aoi = create_geometry_from_payload(data["aoi"]) if data.get("aoi") else None
    point = ee.Geometry.Point([longitude, latitude])
    image_aoi = aoi or point.buffer(lc_scale)
    threshold = data.get("dw_probability_threshold")

    explicit_start = data.get("start_date")
    explicit_end = data.get("end_date")
    if explicit_start and explicit_end:
        image, metadata = get_landcover_image(
            dataset,
            year,
            image_aoi,
            start_date=_reyear_date(explicit_start, year),
            end_date=_reyear_date(explicit_end, year),
            dw_probability_threshold=threshold,
            expected_release_pin=data.get("_server_model_pin"),
        )
    else:
        image, metadata = get_landcover_image(
            dataset,
            year,
            image_aoi,
            int(data.get("start_month", 1)),
            int(data.get("end_month", 12)),
            dw_probability_threshold=threshold,
            expected_release_pin=data.get("_server_model_pin"),
        )

    sampled = image.select(0).reduceRegion(
        reducer=ee.Reducer.first(),
        geometry=point,
        scale=lc_scale,
        maxPixels=1,
    ).getInfo() or {}
    raw_value = next(iter(sampled.values()), None)

    distribution = None
    if aoi:
        summary = summarize_landcover_classes(dataset, image, aoi, lc_scale)
        if summary:
            classes, total_area_ha, _ = summary
            distribution = {"classes": classes, "total_area_ha": total_area_ha}

    class_value = str(int(float(raw_value))) if raw_value is not None else None
    class_info = LAND_COVER_LEGENDS[dataset].get(class_value) if class_value else None
    label = class_info["label"] if class_info else None
    stats = distribution["classes"].get(label) if distribution and label else None

    return {
        "dataset": dataset,
        "dataset_name": LAND_COVER_DATASET_OPTIONS.get(dataset, {}).get("name", dataset),
        "year": year,
        "effective_year": metadata.get("year"),
        "latitude": latitude,
        "longitude": longitude,
        "class_value": int(class_value) if class_value is not None else None,
        "class_name": label,
        "color": class_info["color"] if class_info else None,
        "area_ha": stats.get("area") if stats else None,
        "percentage": stats.get("percentage") if stats else None,
        "total_area_ha": distribution["total_area_ha"] if distribution else None,
    }


def analyze_landcover_hotspots(data: dict) -> dict:
    """Vectorize the from_image.neq(to_image) pixel-change mask (same mask
    analyze_landcover_change_map already computes as a raster) into individual
    change polygons via ee.Image.reduceToVectors, grouped by (from_class,
    to_class) connected components - the piece P0 "hotspot" analysis needs on
    top of the existing pixel-diff raster: per-polygon area, transition
    label, centroid, and (Dynamic World only) mean classification confidence.
    Returned polygons are pre-sorted by area descending and capped to top_n -
    this is a ranked hotspot list, not a full change atlas (reduceToVectors
    over an entire large AOI at native scale is expensive; `min_area_ha`
    drops single-pixel/noise slivers before ranking, `scale` can be set
    coarser than the classification's native resolution to keep it tractable).
    """
    if not data.get("aoi"):
        raise AnalysisError("aoi is required", 400)

    settings = get_settings()
    dataset = data.get("dataset", "Dynamic_World")
    if not isinstance(dataset, str) or dataset not in LAND_COVER_LEGENDS:
        raise AnalysisError(f"Unknown dataset: {dataset}", 400)

    ds_opts = LAND_COVER_DATASET_OPTIONS.get(dataset, {})
    if not ds_opts.get("supports_transition", True):
        raise AnalysisError(
            f"Dataset '{dataset}' tidak mendukung analisis perubahan peta.",
            400,
            extra={"dataset": dataset, "supports_transition": False},
        )

    try:
        from_year = int(data["from_year"])
        to_year = int(data["to_year"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AnalysisError("from_year dan to_year wajib berupa tahun yang valid.", 400) from exc
    start_month = int(data.get("start_month", 1))
    end_month = int(data.get("end_month", 12))
    dw_probability_threshold = data.get("dw_probability_threshold")
    if dw_probability_threshold is not None:
        dw_probability_threshold = float(dw_probability_threshold)
    native_scale = LAND_COVER_NATIVE_SCALE.get(dataset, settings.default_landcover_scale)
    lc_scale = max(int(data.get("scale", native_scale)), native_scale)
    # Vectorizing at native pixel resolution over a large AOI can be very slow/
    # timeout-prone (reduceToVectors is a full connected-component pass, not a
    # simple reduceRegion) - default to 3x coarser unless the caller overrides it.
    vector_scale = int(data.get("vector_scale", lc_scale * 3))
    min_area_ha = max(float(data.get("min_area_ha", 1.0)), 0.0)
    top_n = min(max(int(data.get("top_n", 20)), 1), 100)

    aoi = create_geometry_from_payload(data["aoi"])

    from_start = data.get("from_start_date")
    from_end = data.get("from_end_date")
    to_start = data.get("to_start_date")
    to_end = data.get("to_end_date")
    explicit_start = data.get("start_date")
    explicit_end = data.get("end_date")
    if from_start and from_end and to_start and to_end:
        from_image, from_meta = get_landcover_image(
            dataset, from_year, aoi,
            start_date=from_start, end_date=from_end,
            dw_probability_threshold=dw_probability_threshold,
            expected_release_pin=data.get("_server_model_pin"),
        )
        to_image, to_meta = get_landcover_image(
            dataset, to_year, aoi,
            start_date=to_start, end_date=to_end,
            dw_probability_threshold=dw_probability_threshold,
            expected_release_pin=data.get("_server_model_pin"),
        )
    elif explicit_start and explicit_end:
        from_image, from_meta = get_landcover_image(
            dataset, from_year, aoi,
            start_date=_reyear_date(explicit_start, from_year), end_date=_reyear_date(explicit_end, from_year),
            dw_probability_threshold=dw_probability_threshold,
            expected_release_pin=data.get("_server_model_pin"),
        )
        to_image, to_meta = get_landcover_image(
            dataset, to_year, aoi,
            start_date=_reyear_date(explicit_start, to_year), end_date=_reyear_date(explicit_end, to_year),
            dw_probability_threshold=dw_probability_threshold,
            expected_release_pin=data.get("_server_model_pin"),
        )
    else:
        from_image, from_meta = get_landcover_image(
            dataset,
            from_year,
            aoi,
            start_month,
            end_month,
            dw_probability_threshold=dw_probability_threshold,
            expected_release_pin=data.get("_server_model_pin"),
        )
        to_image, to_meta = get_landcover_image(
            dataset,
            to_year,
            aoi,
            start_month,
            end_month,
            dw_probability_threshold=dw_probability_threshold,
            expected_release_pin=data.get("_server_model_pin"),
        )

    from_image, to_image = _comparison_grid(from_image, to_image, from_meta, to_meta, lc_scale, bool(data.get("include_improbable_classes", False)))
    changed = from_image.neq(to_image)
    transition_band = (
        from_image.toInt32().multiply(_TRANSITION_CODE_MULTIPLIER)
        .add(to_image.toInt32())
        .updateMask(changed)
        .rename("transition")
    )

    vectors = transition_band.reduceToVectors(
        geometry=aoi,
        scale=vector_scale,
        geometryType="polygon",
        eightConnected=True,
        labelProperty="transition",
        reducer=ee.Reducer.countEvery(),
        maxPixels=int(settings.max_pixels),
        crs=LC_EQUAL_AREA_CRS,
        bestEffort=False,
        tileScale=4,
    )
    vectors = vectors.map(lambda f: f.set("area_ha", f.geometry().area(1).divide(10000)))
    vectors = vectors.filter(ee.Filter.gte("area_ha", min_area_ha)).sort("area_ha", False).limit(top_n)

    # Dynamic World confidence (mean of the winning class's probability band
    # across each polygon) - the only dataset in this catalog with a native
    # per-pixel probability surface. Other datasets have no per-pixel
    # confidence source, so `confidence` stays null for them (not fabricated).
    if dataset == "Dynamic_World" or dataset in _GEOSAVE_DYNAMIC_WORLD_DATASETS:
        if to_start and to_end:
            confidence_start, confidence_end = to_start, _exclusive_end_date(to_end)
        elif explicit_start and explicit_end:
            confidence_start = _reyear_date(explicit_start, to_year)
            confidence_end = _exclusive_end_date(_reyear_date(explicit_end, to_year))
        else:
            confidence_start, confidence_end = build_date_range(to_meta.get("year", to_year), start_month, end_month)
        dw_to = (
            ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1")
            .filterDate(confidence_start, confidence_end).filterBounds(aoi)
        )
        confidence_image = _dw_class_confidence(dw_to, to_image)
        vectors = confidence_image.reduceRegions(collection=vectors, reducer=ee.Reducer.mean(), scale=lc_scale, crs=LC_EQUAL_AREA_CRS, tileScale=4)
    elif to_meta.get("confidence_available"):
        from app.services.landcover_model_service import get_model_image
        period = to_meta["date_range"]
        _, _, confidence_image = get_model_image(dataset, to_meta["year"], aoi, period["start"], _exclusive_end_date(period["end"]), dw_probability_threshold,
                                                   with_confidence=True, expected_release_pin=to_meta.get("model_release"))
        if confidence_image is not None:
            vectors = confidence_image.updateMask(to_image.mask()).reduceRegions(collection=vectors, reducer=ee.Reducer.mean(), scale=lc_scale, crs=LC_EQUAL_AREA_CRS, tileScale=4)

    try:
        raw_features = vectors.getInfo().get("features", [])
    except Exception as e:  # noqa: BLE001
        logger.error(f"Hotspot vectorization failed: {e}")
        raise AnalysisError(
            "Vectorisasi hotspot gagal (kemungkinan AOI terlalu besar untuk skala ini) - coba perbesar `scale`/`vector_scale` atau perkecil AOI.",
            422,
        )

    legend = LAND_COVER_LEGENDS.get(dataset, {})

    def class_info(code: int) -> dict:
        entry = legend.get(str(code), {})
        return {"value": code, "label": entry.get("label", str(code)), "color": entry.get("color", "#999999")}

    hotspots = []
    for f in raw_features:
        props = f.get("properties", {})
        code = int(props.get("transition", 0))
        from_class, to_class = divmod(code, _TRANSITION_CODE_MULTIPLIER)
        geom = f.get("geometry")
        if not geom:
            continue
        centroid = None
        try:
            ring = geom["coordinates"][0] if geom["type"] == "Polygon" else geom["coordinates"][0][0]
            centroid = [round(sum(c[0] for c in ring) / len(ring), 6), round(sum(c[1] for c in ring) / len(ring), 6)]
        except Exception:  # noqa: BLE001, S110 - centroid is a display nicety; hotspot is still reported without it
            pass
        hotspots.append({
            "area_ha": round(float(props.get("area_ha", 0)), 2),
            "from_class": class_info(from_class),
            "to_class": class_info(to_class),
            "centroid": centroid,
            "geometry": geom,
            "confidence": round(float(props["mean"]), 3) if "mean" in props and props["mean"] is not None else None,
        })

    return {
        "dataset": dataset,
        "dataset_name": LAND_COVER_DATASET_OPTIONS.get(dataset, {}).get("name", dataset),
        "from_year": from_year,
        "to_year": to_year,
        "from_effective_year": from_meta.get("year"),
        "to_effective_year": to_meta.get("year"),
        "resolution": f"{lc_scale}m",
        "vector_scale": vector_scale,
        "min_area_ha": min_area_ha,
        "hotspot_count": len(hotspots),
        "confidence_available": dataset == "Dynamic_World" or dataset in _GEOSAVE_DYNAMIC_WORLD_DATASETS or bool(to_meta.get("confidence_available")),
        "confidence_calibrated": to_meta.get("confidence_calibrated"),
        "comparison_crs": "EPSG:6933",
        "source_metadata": {"from": from_meta, "to": to_meta},
        "hotspots": hotspots,
    }
