"""Uploaded and reference models share one registry schema and namespace (finding C-8)."""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models.reference_model_review import ReferenceModelReview
from app.db.models.uploaded_model import UploadedModel
from app.services import model_catalog_service
from app.services.model_catalog_service import (
    REGISTRY_FIELDS, definition_sha256, record_reference_review, unified_registry,
)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite_json(_type, _compiler, **_kwargs):
    return "JSON"


def _db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    UploadedModel.__table__.create(engine)
    ReferenceModelReview.__table__.create(engine)
    return sessionmaker(bind=engine, autoflush=False)()


def _upload(db, name, *, state="experimental", model_type="carbon", sha="a" * 64):
    db.add(UploadedModel(name=name, display_name=name.title(), model_type=model_type, filename=f"{name}.onnx",
                         filepath=f"/m/{name}.onnx", is_active=False, lifecycle_state=state, artifact_sha256=sha,
                         metadata_json={"format": "onnx", "algorithm": "xgb", "compatible_reference_datasets": []}))
    db.commit()


def _reference(name, **metadata):
    return {"name": name, "display_name": name, "model_type": "carbon", "algorithm": "RF",
            "metadata_json": {"gee_deployable": True, "builtin": True, "compatible_reference_datasets": ["GEDI_L4A_MONTHLY"],
                              **metadata}}


def test_every_entry_has_exactly_the_registry_fields(monkeypatch):
    monkeypatch.setattr(model_catalog_service, "granite_biomass_model", lambda: _reference("granite", provider="ibm", builtin=False))
    monkeypatch.setattr(model_catalog_service, "builtin_carbon_models", lambda *_a, **_k: [_reference("pool_rf_x")])
    db = _db()
    _upload(db, "uploaded_one")
    entries = unified_registry(db)
    assert {entry["origin"] for entry in entries} == {"uploaded", "reference"}
    for entry in entries:
        assert tuple(entry) == REGISTRY_FIELDS


def test_reference_models_are_fixed_and_uploads_keep_their_lifecycle(monkeypatch):
    monkeypatch.setattr(model_catalog_service, "granite_biomass_model", lambda: None)
    monkeypatch.setattr(model_catalog_service, "builtin_carbon_models", lambda *_a, **_k: [_reference("pool_rf_x")])
    db = _db()
    _upload(db, "waiting", state="review_pending")
    by_key = {entry["key"]: entry for entry in unified_registry(db)}
    assert by_key["waiting"]["lifecycle_state"] == "review_pending" and by_key["waiting"]["is_active"] is False
    assert by_key["waiting"]["artifact_sha256"] == "a" * 64
    assert by_key["pool_rf_x"]["lifecycle_state"] == "reference" and by_key["pool_rf_x"]["is_active"] is True
    assert by_key["pool_rf_x"]["is_default"] is False and by_key["pool_rf_x"]["gee_deployable"] is True


def test_a_name_is_never_listed_twice_and_an_upload_wins_over_a_reference_name(monkeypatch):
    monkeypatch.setattr(model_catalog_service, "granite_biomass_model", lambda: None)
    monkeypatch.setattr(model_catalog_service, "builtin_carbon_models", lambda *_a, **_k: [_reference("clash")])
    db = _db()
    _upload(db, "clash")
    entries = [entry for entry in unified_registry(db) if entry["key"] == "clash"]
    assert len(entries) == 1 and entries[0]["origin"] == "uploaded"


def test_model_type_filter_excludes_reference_carbon_models(monkeypatch):
    monkeypatch.setattr(model_catalog_service, "granite_biomass_model", lambda: _reference("granite"))
    monkeypatch.setattr(model_catalog_service, "builtin_carbon_models", lambda *_a, **_k: [_reference("pool_rf_x")])
    db = _db()
    _upload(db, "cover", model_type="landcover")
    entries = unified_registry(db, model_type="landcover")
    assert [entry["key"] for entry in entries if entry["origin"] == "uploaded"] == ["cover"]
    assert {entry["registry"] for entry in entries} == {"landcover"} and all(entry["model_type"] == "landcover" for entry in entries)


def test_the_real_reference_models_all_fit_the_schema():
    db = _db()
    entries = unified_registry(db)
    reference = [entry for entry in entries if entry["origin"] == "reference"]
    assert reference, "built-in carbon models must be part of the registry"
    assert all(tuple(entry) == REGISTRY_FIELDS and entry["key"] for entry in reference)
    assert len({entry["key"] for entry in entries}) == len(entries)


def _no_granite(monkeypatch, models):
    monkeypatch.setattr(model_catalog_service, "granite_biomass_model", lambda: None)
    monkeypatch.setattr(model_catalog_service, "builtin_carbon_models", lambda *_a, **_k: models)


def test_disaster_and_landcover_catalogs_are_part_of_the_registry():
    entries = unified_registry(_db())
    registries = {entry["registry"] for entry in entries if entry["origin"] == "reference"}
    assert {"carbon", "disaster", "landcover"} <= registries
    disaster = [entry for entry in entries if entry["registry"] == "disaster"]
    landcover = [entry for entry in entries if entry["registry"] == "landcover"]
    assert len(disaster) >= 20 and {"AlphaEarth_RF", "Copernicus_LCFM10"} <= {entry["key"] for entry in landcover}
    assert all(entry["definition_sha256"] and len(entry["definition_sha256"]) == 64 for entry in disaster + landcover)
    assert all(entry["review_status"] == "unreviewed" for entry in disaster + landcover)


def test_definition_digest_ignores_environment_state_but_not_the_definition():
    base = {"name": "m", "algorithm": "RF", "version": "1", "metadata": {"target": "AGB", "runtime_state": "ready"}}
    same = {**base, "metadata": {"target": "AGB", "runtime_state": "download_on_first_use", "available": True}}
    changed = {**base, "metadata": {"target": "BGB", "runtime_state": "ready"}}
    assert definition_sha256(base) == definition_sha256(same) != definition_sha256(changed)


def test_review_cycle_unreviewed_approved_then_needs_review_after_the_definition_changes(monkeypatch):
    db = _db()
    model = _reference("pool_rf_x", target_pool="agb")
    _no_granite(monkeypatch, [model])
    status = lambda: next(e for e in unified_registry(db) if e["key"] == "pool_rf_x")  # noqa: E731
    assert status()["review_status"] == "unreviewed"

    record_reference_review(db, registry="carbon", key="pool_rf_x", decision="approved",
                            reason="Metode dan sumber data diperiksa pemeriksa independen.", reviewer_id=5)
    entry = status()
    assert (entry["review_status"], entry["reviewer_id"]) == ("approved", 5) and entry["reviewed_at"]

    model["metadata_json"]["target_pool"] = "bgb"  # the definition changes in a later release
    assert status()["review_status"] == "needs_review"

    record_reference_review(db, registry="carbon", key="pool_rf_x", decision="rejected",
                            reason="Definisi baru belum memenuhi syarat validasi.", reviewer_id=5)
    assert status()["review_status"] == "rejected"
    model["metadata_json"]["target_pool"] = "agb"  # back to the approved definition
    assert status()["review_status"] == "approved"
    assert db.query(ReferenceModelReview).count() == 2


def test_review_of_unknown_or_invalid_input_is_refused(monkeypatch):
    import pytest

    db = _db()
    _no_granite(monkeypatch, [_reference("known")])
    with pytest.raises(LookupError):
        record_reference_review(db, registry="carbon", key="missing", decision="approved", reason="x" * 12, reviewer_id=None)
    with pytest.raises(ValueError):
        record_reference_review(db, registry="carbon", key="known", decision="maybe", reason="x" * 12, reviewer_id=None)
