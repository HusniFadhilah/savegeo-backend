"""Year/model/AOI-specific summaries that survive the map-ID cache lifetime."""
import hashlib
import json
import logging
from copy import deepcopy
from datetime import UTC, date, datetime

from app.db.models.carbon_annual_estimate import CarbonAnnualEstimate

logger = logging.getLogger(__name__)

# Bump when predictor compositing or the map mask changes; otherwise annual
# summaries computed with the older raster coverage would be reused.
ANNUAL_ALGORITHM_VERSION = "landsat-annual-signed-feature-grid-v4"


def _canonical_aoi_identity(aoi):
    """Hash geometry only so admin AOIs share cache rows across labels and UI sources."""
    if not isinstance(aoi, dict):
        return aoi
    geometry = aoi.get("geojson")
    if isinstance(geometry, dict):
        if geometry.get("type") == "Feature":
            geometry = geometry.get("geometry")
        elif geometry.get("type") == "FeatureCollection":
            geometry = {
                "type": "FeatureCollection",
                "features": [
                    {"type": "Feature", "geometry": feature.get("geometry"), "properties": {}}
                    for feature in geometry.get("features", []) if isinstance(feature, dict)
                ],
            }
        return {"geojson": geometry}
    if all(key in aoi for key in ("west", "south", "east", "north")):
        return {"bounds": [float(aoi[key]) for key in ("west", "south", "east", "north")]}
    return aoi


def estimate_identity(data, model, analysis_year, reference_year, scale, today=None):
    today = today or datetime.now(UTC).date()
    # Historical years are complete; the current year must acquire new imagery.
    observed_through = min(date(analysis_year, 12, 31), today)
    aoi_json = json.dumps(_canonical_aoi_identity(data["aoi"]), sort_keys=True, separators=(",", ":"), allow_nan=False)
    aoi_checksum = hashlib.sha256(aoi_json.encode()).hexdigest()
    identity = {
        # Distribution/quantiles are part of the stored response since schema 2.
        "schema": 2, "year": analysis_year, "reference_year": reference_year,
        "observed_through": observed_through.isoformat(), "aoi": aoi_checksum,
        "dataset": data["reference_dataset"], "model": model["name"],
        "version": model.get("version"), "metadata": model["metadata_json"],
        "artifact_sha256": model.get("artifact_sha256"), "approval_digest": model.get("approval_digest"),
        "release_manifest_sha256": model.get("release_manifest_sha256"),
        "scale": scale, "clipped": bool(data.get("clip_to_aoi", True)),
        "algorithm": ANNUAL_ALGORITHM_VERSION + (
            "-detritus-land-sampling-v1" if data["reference_dataset"] in {
                "TROPICAL_LITTER_REFERENCE", "TROPICAL_DEADWOOD_REFERENCE"
            } else ""
        ) + ("-l4a-footprint-sampling-v1" if data["reference_dataset"] == "GEDI_L4A_MONTHLY"
             and model["metadata_json"].get("training_mode") == "reference_raster" else ""),
    }
    key = hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()
    return key, aoi_checksum, observed_through


def load_summary(db, key):
    try:
        row = db.get(CarbonAnnualEstimate, key)
        return deepcopy(row.summary) if row else None
    except Exception:  # noqa: BLE001 - storage must not prevent a fresh analysis
        db.rollback()
        logger.warning("Annual carbon summary read failed", exc_info=True)
        return None


def save_summary(db, identity, data, model, analysis_year, reference_year, summary):
    key, aoi_checksum, observed_through = identity
    try:
        if db.get(CarbonAnnualEstimate, key) is None:
            db.add(CarbonAnnualEstimate(
                cache_key=key, analysis_year=analysis_year, reference_year=reference_year,
                dataset_key=data["reference_dataset"], model_name=model["name"],
                aoi_checksum=aoi_checksum, observed_through=observed_through,
                summary=deepcopy(summary),
            ))
            db.commit()
        return True
    except Exception:  # noqa: BLE001 - include concurrent writers; keep successful result
        db.rollback()
        logger.warning("Annual carbon summary write failed", exc_info=True)
        return False
