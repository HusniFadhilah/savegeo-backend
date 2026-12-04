from app.api.routes.admin import _safe_model_stem, _ensure_model_execution_permission
from fastapi import HTTPException
from types import SimpleNamespace
import pytest
from app.repositories import uploaded_model_repo
import hashlib


def test_model_stem_cannot_escape_model_directory():
    stem = _safe_model_stem("..\\..\\outside/model")
    assert stem == "outside_model"
    assert "\\" not in stem
    assert "/" not in stem


def test_model_stem_has_safe_fallback():
    assert _safe_model_stem("...---") == "model"


@pytest.mark.parametrize("name", ["../outside", "..\\outside", "/absolute", "C:\\outside"])
def test_model_lookup_cannot_escape_model_directory(tmp_path, monkeypatch, name):
    root = tmp_path / "models"
    root.mkdir()
    (tmp_path / "outside.pkl").write_bytes(b"untrusted")
    monkeypatch.setattr(uploaded_model_repo, "get_settings", lambda: SimpleNamespace(model_path=root))
    query = SimpleNamespace(first=lambda: None)
    query.filter_by = lambda **_kwargs: query
    db = SimpleNamespace(query=lambda _model: query)
    assert uploaded_model_repo.get_active_model_path(db, "carbon", name) is None


def test_model_lookup_accepts_only_files_under_model_root(tmp_path, monkeypatch):
    root = tmp_path / "models"
    root.mkdir()
    model = root / "valid.onnx"
    model_bytes = b"trusted"
    model.write_bytes(model_bytes)
    monkeypatch.setattr(uploaded_model_repo, "get_settings", lambda: SimpleNamespace(model_path=root))
    monkeypatch.setattr(uploaded_model_repo, "_has_current_review", lambda *_args: True)
    monkeypatch.setattr(uploaded_model_repo, "verify_registered_model_release", lambda *_args: True)
    query = SimpleNamespace(first=lambda: SimpleNamespace(
        filepath=str(model), filename=model.name, artifact_sha256=hashlib.sha256(model_bytes).hexdigest()
    ))
    query.filter_by = lambda **_kwargs: query
    db = SimpleNamespace(query=lambda _model: query)
    assert uploaded_model_repo.get_active_model_path(db, "carbon", "valid") == str(model.resolve())


def test_unregistered_onnx_cannot_bypass_activation(tmp_path, monkeypatch):
    model = tmp_path / 'unreviewed.onnx'
    model.write_bytes(b'not-activated')
    monkeypatch.setattr(uploaded_model_repo, 'get_settings', lambda: SimpleNamespace(model_path=tmp_path))
    query = SimpleNamespace(first=lambda: None)
    query.filter_by = lambda **_kwargs: query
    db = SimpleNamespace(query=lambda _model: query)
    assert uploaded_model_repo.get_active_model_path(db, 'carbon', 'unreviewed') is None


def test_active_registry_row_without_a_trusted_release_signature_is_not_loaded(tmp_path, monkeypatch):
    root = tmp_path / "models"
    root.mkdir()
    artifact = root / "unsigned.onnx"
    raw = b"registered but unsigned"
    artifact.write_bytes(raw)
    row = SimpleNamespace(
        filepath=str(artifact), filename=artifact.name,
        artifact_sha256=hashlib.sha256(raw).hexdigest(),
        release_signature_verified=False,
    )
    query = SimpleNamespace(first=lambda: row)
    query.filter_by = lambda **_kwargs: query
    monkeypatch.setattr(uploaded_model_repo, "_has_current_review", lambda *_args: True)
    monkeypatch.setattr(uploaded_model_repo, "get_settings", lambda: SimpleNamespace(model_path=root))
    db = SimpleNamespace(query=lambda _model: query)
    assert uploaded_model_repo.get_active_model_path(db, "carbon", "unsigned") is None


def test_registered_model_outside_root_cannot_be_loaded(tmp_path, monkeypatch):
    root = tmp_path / "models"
    root.mkdir()
    outside = tmp_path / "outside.pkl"
    outside.write_bytes(b"untrusted")
    row = SimpleNamespace(filepath=str(outside), filename="../outside.pkl")
    query = SimpleNamespace(first=lambda: row)
    query.filter_by = lambda **_kwargs: query
    monkeypatch.setattr(uploaded_model_repo, "_has_current_review", lambda *_args: True)
    monkeypatch.setattr(uploaded_model_repo, "get_settings", lambda: SimpleNamespace(model_path=root))
    db = SimpleNamespace(query=lambda _model: query)
    assert uploaded_model_repo.get_active_model_path(db, "carbon") is None


def test_pickle_record_does_not_fall_back_to_sibling_onnx(tmp_path, monkeypatch):
    root = tmp_path / "models"
    root.mkdir()
    (root / "legacy.onnx").write_bytes(b"onnx sibling is not the registered pickle")
    row = SimpleNamespace(filepath=str(root / "legacy.pkl"), filename="legacy.pkl",
                           artifact_sha256=hashlib.sha256(b"onnx sibling is not the registered pickle").hexdigest())
    query = SimpleNamespace(first=lambda: row)
    query.filter_by = lambda **_kwargs: query
    monkeypatch.setattr(uploaded_model_repo, "_has_current_review", lambda *_args: True)
    monkeypatch.setattr(uploaded_model_repo, "get_settings", lambda: SimpleNamespace(model_path=root))
    db = SimpleNamespace(query=lambda _model: query)
    assert uploaded_model_repo.get_active_model_path(db, "carbon", "legacy") is None


def test_catalog_editor_cannot_upload_executable_model():
    editor = SimpleNamespace(role_id=1, role=SimpleNamespace(permissions=[SimpleNamespace(code="model.write")]))
    with pytest.raises(HTTPException) as error:
        _ensure_model_execution_permission(editor)
    assert error.value.status_code == 403
    _ensure_model_execution_permission(SimpleNamespace(role_id=None, role=None, is_superuser=True))
