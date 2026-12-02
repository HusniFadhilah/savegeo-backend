"""Uploaded and reference models share one registry schema and namespace (finding C-8)."""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models.uploaded_model import UploadedModel
from app.services import model_catalog_service
from app.services.model_catalog_service import REGISTRY_FIELDS, unified_registry


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite_json(_type, _compiler, **_kwargs):
    return "JSON"


def _db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    UploadedModel.__table__.create(engine)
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
    assert [entry["key"] for entry in unified_registry(db, model_type="landcover")] == ["cover"]


def test_the_real_reference_models_all_fit_the_schema():
    db = _db()
    entries = unified_registry(db)
    reference = [entry for entry in entries if entry["origin"] == "reference"]
    assert reference, "built-in carbon models must be part of the registry"
    assert all(tuple(entry) == REGISTRY_FIELDS and entry["key"] for entry in reference)
    assert len({entry["key"] for entry in entries}) == len(entries)
