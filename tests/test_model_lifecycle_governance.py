from pathlib import Path
from types import SimpleNamespace

from app.repositories import uploaded_model_repo
from app.services import model_lifecycle
from app.services.model_lifecycle import approval_digest


def test_approval_digest_binds_inference_relevant_model_context():
    model = SimpleNamespace(
        id=7,
        artifact_sha256="a" * 64,
        name="carbon-model",
        model_type="carbon",
        algorithm="ridge",
        version="1.0",
        feature_names=["b2", "b3"],
        metrics={"cv_metrics": {"r2_mean": 0.7}},
        metadata_json={"format": "onnx", "target_unit": "Mg C/ha"},
    )
    evaluation = SimpleNamespace(
        id=9,
        dataset_sha256="b" * 64,
        manifest={"split_method": "spatial_holdout"},
        metrics={"r2": 0.7},
    )
    original = approval_digest(model, evaluation)
    model.metadata_json = {**model.metadata_json, "target_unit": "g/kg"}
    assert approval_digest(model, evaluation) != original


def test_joblib_load_is_confined_to_the_isolated_conversion_worker():
    backend_root = Path(__file__).resolve().parents[1]
    load_sites = []
    for area in (backend_root / "app", backend_root / "scripts"):
        for path in area.rglob("*.py"):
            if "joblib.load(" in path.read_text(encoding="utf-8"):
                load_sites.append(path.relative_to(backend_root).as_posix())
    assert load_sites == ["scripts/model_conversion_worker.py"]


def test_parallel_named_onnx_models_have_separate_activation_scopes():
    first = SimpleNamespace(name="agb-model", metadata_json={"format": "onnx"})
    second = SimpleNamespace(name="soc-model", metadata_json={"format": "onnx"})
    assert model_lifecycle._activation_scope(first) != model_lifecycle._activation_scope(second)


def test_legacy_import_registers_only_inactive_onnx(tmp_path, monkeypatch):
    import hashlib
    import json

    from app.db.models.audit_log import AuditLog
    from app.db.models.uploaded_model import UploadedModel
    from app.inference import safe_model

    artifact = tmp_path / "carbon_reference.onnx"
    artifact.write_bytes(b"test onnx bytes")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    artifact.with_suffix(".json").write_text(json.dumps({
        "algorithm": "ridge", "feature_names": ["b2", "b3"], "artifact_sha256": digest,
    }), encoding="utf-8")
    monkeypatch.setattr(safe_model, "validate_onnx", lambda _raw: None)

    class FakeQuery:
        def __init__(self, database):
            self.database = database
            self.name = None

        def filter_by(self, **filters):
            self.name = filters.get("name")
            return self

        def first(self):
            return self.database.models.get(self.name)

    class FakeDB:
        def __init__(self):
            self.models = {}
            self.audit = []

        def query(self, _model):
            return FakeQuery(self)

        def add(self, row):
            if isinstance(row, UploadedModel):
                self.models[row.name] = row
            elif isinstance(row, AuditLog):
                self.audit.append(row)

        def flush(self):
            pass

        def commit(self):
            pass

    database = FakeDB()
    result = uploaded_model_repo.import_legacy_models(database, str(tmp_path), actor_id=12)
    model = database.models["carbon_reference"]
    assert result["imported"] == 1
    assert model.lifecycle_state == "experimental"
    assert model.is_active is False and model.is_default is False
    assert model.imported_by == 12 and model.uploaded_by is None
    assert model.metadata_json["provenance_status"] == "local_sidecar_sha256_only_untrusted"
    assert any(event.action == "model.import" for event in database.audit)
