"""Single public catalog for built-in, approved, and optional carbon models."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from typing import Any

from sqlalchemy.orm import Session

from app.db.models.uploaded_model import UploadedModel
from app.registries.carbon_dataset_registry import canonical_carbon_dataset_key
from app.registries.carbon_pool_models import builtin_carbon_models
from app.registries.granite_biomass_registry import granite_biomass_model
from app.registries.model_compatibility import backfill_legacy_metadata, get_compatible_datasets


def list_carbon_models(
    db: Session,
    *,
    target_dataset: str | None = None,
    gee_deployable: bool | None = None,
    include_fallback: bool = False,
) -> list[dict[str, Any]]:
    """Combine model sources without deleting or mutating their legacy records."""
    requested_key = canonical_carbon_dataset_key(target_dataset) if target_dataset else None
    results: list[dict[str, Any]] = []
    names: set[str] = set()

    uploaded = (
        db.query(UploadedModel)
        .filter_by(model_type="carbon", is_active=True, lifecycle_state="active")
        .filter(UploadedModel.metadata_json["format"].as_string() == "onnx")
        .order_by(UploadedModel.id)
        .all()
    )
    for row in uploaded:
        model = row.to_dict_public(include_path=False)
        metadata = backfill_legacy_metadata(model.get("metadata_json"), model.get("name", ""))
        model["metadata_json"] = metadata
        if requested_key and requested_key not in get_compatible_datasets(metadata):
            continue
        if gee_deployable is not None and bool(metadata.get("gee_deployable")) != gee_deployable:
            continue
        if model["name"] not in names:
            results.append(model)
            names.add(model["name"])

    uploaded_compatible_keys = {
        key
        for model in results
        for key in get_compatible_datasets(model.get("metadata_json") or {})
    }

    if gee_deployable is not True:
        granite = granite_biomass_model()
        if granite and (requested_key is None or requested_key in granite["metadata_json"].get("compatible_reference_datasets", [])):
            if granite["name"] not in names:
                results.append(granite)
                names.add(granite["name"])

    if gee_deployable is not False:
        for model in builtin_carbon_models(target_dataset, db=db, include_fallback=include_fallback):
            metadata = model.get("metadata_json") or {}
            if (
                not include_fallback
                and model.get("name", "").startswith("pool_rf_")
                and canonical_carbon_dataset_key(metadata.get("target_dataset_key", ""))
                in uploaded_compatible_keys
            ):
                continue
            if requested_key and requested_key not in get_compatible_datasets(metadata):
                continue
            if gee_deployable is not None and bool(metadata.get("gee_deployable")) != gee_deployable:
                continue
            if model["name"] not in names:
                results.append(model)
                names.add(model["name"])

    return results


def list_models(
    db: Session,
    *,
    model_type: str | None = None,
    target_dataset: str | None = None,
    gee_deployable: bool | None = None,
    include_fallback: bool = False,
    offset: int = 0,
    limit: int = 100,
) -> dict[str, Any]:
    if model_type in (None, "carbon"):
        all_models = list_carbon_models(
            db,
            target_dataset=target_dataset,
            gee_deployable=gee_deployable,
            include_fallback=include_fallback,
        )
    else:
        rows = (
            db.query(UploadedModel)
            .filter_by(model_type=model_type, is_active=True, lifecycle_state="active")
            .filter(UploadedModel.metadata_json["format"].as_string() == "onnx")
            .order_by(UploadedModel.id)
            .all()
        )
        all_models = [row.to_dict_public(include_path=False) for row in rows]
    page = all_models[offset : offset + limit]
    return {
        "models": page,
        "count": len(page),
        "total": len(all_models),
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < len(all_models),
    }


def get_carbon_model(name: str, db: Session) -> dict[str, Any] | None:
    return next((model for model in list_carbon_models(db) if model.get("name") == name), None)


REGISTRY_FIELDS = (
    "key", "display_name", "model_type", "algorithm", "origin", "lifecycle_state", "is_active", "is_default",
    "format", "artifact_sha256", "compatible_datasets", "gee_deployable", "preliminary", "provider",
    "registry", "definition_sha256", "review_status", "reviewed_at", "reviewer_id",
)
# Values that change with the environment (files present, flags, years), not with the definition.
_VOLATILE = {"runtime_state", "assets_ready", "available", "availability_reason", "enabled", "year_min", "year_max",
             "supported_years"}
UPLOAD_REVIEW_STATUS = {"active": "approved", "approved": "approved", "rejected": "rejected",
                        "review_pending": "pending"}


def definition_sha256(identity: dict[str, Any]) -> str:
    """Stable digest of what a reference model *is*; a changed definition needs a new review."""
    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: clean(v) for k, v in sorted(value.items()) if k not in _VOLATILE}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        return value

    canonical = json.dumps(clean(identity), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _registry_entry(model: dict[str, Any], *, origin: str, registry: str = "carbon") -> dict[str, Any]:
    """One normalized registry row; uploaded and reference models share exactly these fields."""
    metadata = model.get("metadata_json") or {}
    reference = origin == "reference"
    lifecycle = "reference" if reference else model.get("lifecycle_state")
    return {
        "key": model.get("name"),
        "display_name": model.get("display_name") or model.get("name"),
        "model_type": model.get("model_type"),
        "algorithm": model.get("algorithm") or metadata.get("algorithm"),
        "origin": origin,
        # Reference models are shipped with the code and cannot be edited or deleted through the upload
        # lifecycle, so their state is fixed; their review is recorded separately (review_status).
        "lifecycle_state": lifecycle,
        "is_active": bool(model.get("is_active", True)) if reference else bool(model.get("is_active")),
        "is_default": False if reference else bool(model.get("is_default")),
        "format": metadata.get("format") or ("builtin" if metadata.get("builtin") else metadata.get("provider")),
        "artifact_sha256": model.get("artifact_sha256") or metadata.get("artifact_sha256"),
        "compatible_datasets": sorted(get_compatible_datasets(metadata)) if metadata else [],
        "gee_deployable": bool(metadata.get("gee_deployable")),
        "preliminary": bool(metadata.get("preliminary") or metadata.get("experimental")),
        "provider": metadata.get("provider"),
        "registry": registry,
        "definition_sha256": definition_sha256({"name": model.get("name"), "model_type": model.get("model_type"),
                                                "algorithm": model.get("algorithm"), "version": model.get("version"),
                                                "metadata": metadata}) if reference else None,
        "review_status": None if reference else UPLOAD_REVIEW_STATUS.get(str(lifecycle), "not_requested"),
        "reviewed_at": None if reference else _iso(model.get("approved_at")),
        "reviewer_id": None if reference else model.get("approved_by"),
    }


def _iso(value: Any) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value else None)


def _disaster_reference_models() -> list[dict[str, Any]]:
    from app.registries import disaster_model_registry

    models = []
    for entry in disaster_model_registry.list_models(enabled_only=False):
        models.append({
            "name": entry["model_id"], "display_name": entry.get("user_label") or entry["model_id"],
            "model_type": "disaster", "algorithm": entry.get("damage_model") and "damage_model" or entry.get("category"),
            "version": entry.get("version"), "is_active": bool(entry.get("enabled")),
            "metadata_json": {"provider": "builtin_disaster", "builtin": True,
                              "preliminary": entry.get("validation_status") != "validated",
                              "category": entry.get("category"), "validation_status": entry.get("validation_status"),
                              "satellite": entry.get("satellite"), "resolution_m": entry.get("resolution_m"),
                              "required_sources": entry.get("required_sources"),
                              "temporal_mode": entry.get("temporal_mode"), "output_type": entry.get("output_type")},
        })
    return models


def _landcover_reference_models() -> list[dict[str, Any]]:
    try:
        from app.registries.landcover_dataset_registry import LAND_COVER_DATASET_OPTIONS
        from app.services.landcover_model_service import MODEL_KEYS, RF_KEYS
    except Exception:  # noqa: BLE001 - the catalog must still list the other registries without Earth Engine
        return []
    models = []
    for key in sorted(MODEL_KEYS):
        option = LAND_COVER_DATASET_OPTIONS.get(key) or {}
        models.append({
            "name": key, "display_name": option.get("name") or key, "model_type": "landcover",
            "algorithm": "Random Forest" if key in RF_KEYS else "foundation model prediction",
            "version": option.get("collection_version"), "is_active": bool(option.get("available", False)),
            "metadata_json": {"provider": option.get("provider") or "builtin_landcover", "builtin": True,
                              "gee_deployable": True, "preliminary": True,
                              "class_schema": option.get("class_schema"), "resolution": option.get("resolution"),
                              "coverage": option.get("coverage"), "model_status": option.get("model_status")},
        })
    return models


def _review_state(db: Session, entries: list[dict[str, Any]]) -> None:
    """Fill ``review_status`` for reference entries from the recorded reviews (one query)."""
    from app.db.models.reference_model_review import ReferenceModelReview

    keys = [entry["key"] for entry in entries if entry["origin"] == "reference"]
    reviews: dict[tuple[str, str], list[ReferenceModelReview]] = {}
    if keys:
        for row in db.query(ReferenceModelReview).filter(ReferenceModelReview.model_key.in_(keys)).order_by(
                ReferenceModelReview.created_at.desc(), ReferenceModelReview.id.desc()).all():
            reviews.setdefault((row.registry_name, row.model_key), []).append(row)
    for entry in entries:
        if entry["origin"] != "reference":
            continue
        rows = reviews.get((entry["registry"], entry["key"]), [])
        current = next((row for row in rows if row.definition_sha256 == entry["definition_sha256"]), None)
        if current is not None:
            entry["review_status"] = current.decision
            entry["reviewed_at"] = _iso(current.created_at)
            entry["reviewer_id"] = current.reviewer_id
        else:
            entry["review_status"] = "needs_review" if rows else "unreviewed"


def unified_registry(db: Session, *, model_type: str | None = None) -> list[dict[str, Any]]:
    """Every model the platform can run, in one schema (finding C-8).

    Uploaded rows keep their upload lifecycle. Reference models (built-in carbon methods, saved reference
    models, Granite, disaster models, land-cover models) appear with ``origin="reference"``, a digest of
    their definition, and a review state: ``unreviewed``, ``approved``/``rejected`` for the exact definition
    reviewed, or ``needs_review`` once the definition changed after a review. The review is a record; it
    does not switch a model on or off.
    """
    query = db.query(UploadedModel)
    if model_type:
        query = query.filter_by(model_type=model_type)
    entries = [_registry_entry({**row.to_dict_public(include_path=False), "artifact_sha256": row.artifact_sha256,
                                "approved_at": row.approved_at, "approved_by": row.approved_by}, origin="uploaded",
                               registry=row.model_type or "carbon") for row in query.order_by(UploadedModel.id).all()]
    taken = {(entry["registry"], entry["key"]) for entry in entries}
    sources: list[tuple[str, list[dict[str, Any]]]] = []
    if model_type in (None, "carbon"):
        carbon: list[dict[str, Any]] = []
        granite = granite_biomass_model()
        if granite:
            carbon.append(granite)
        carbon.extend(builtin_carbon_models(None, db=db, include_fallback=True))
        sources.append(("carbon", carbon))
    if model_type in (None, "disaster"):
        sources.append(("disaster", _disaster_reference_models()))
    if model_type in (None, "landcover"):
        sources.append(("landcover", _landcover_reference_models()))
    for registry, models in sources:
        for model in models:
            if (registry, model["name"]) not in taken:
                entries.append(_registry_entry(model, origin="reference", registry=registry))
                taken.add((registry, model["name"]))
    _review_state(db, entries)
    return entries


def record_reference_review(db: Session, *, registry: str, key: str, decision: str, reason: str,
                            reviewer_id: int | None) -> dict[str, Any]:
    """Record a review of the *current* definition of a reference model; a re-review replaces the old decision."""
    from app.db.models.reference_model_review import ReferenceModelReview

    if decision not in {"approved", "rejected"}:
        raise ValueError("decision must be approved or rejected")
    entry = next((item for item in unified_registry(db, model_type=registry)
                  if item["origin"] == "reference" and item["registry"] == registry and item["key"] == key), None)
    if entry is None:
        raise LookupError("reference model not found")
    row = db.query(ReferenceModelReview).filter_by(model_key=key, definition_sha256=entry["definition_sha256"]).first()
    if row is None:
        row = ReferenceModelReview(model_key=key, registry_name=registry, definition_sha256=entry["definition_sha256"],
                                   decision=decision, reason=reason, reviewer_id=reviewer_id)
        db.add(row)
    else:
        row.decision, row.reason, row.reviewer_id = decision, reason, reviewer_id
        row.created_at = dt.datetime.now(dt.UTC)
    db.commit()
    return {"key": key, "registry": registry, "definition_sha256": entry["definition_sha256"], "decision": decision}
