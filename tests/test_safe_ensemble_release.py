import base64
import copy
import json
from types import SimpleNamespace

import numpy as np
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sklearn.ensemble import ExtraTreesRegressor, GradientBoostingRegressor, RandomForestRegressor

from app.inference.safe_ensemble import parse_ensemble, predict_ensemble
from app.services.carbon_saved_models import tree_string, PREDICTOR_CONTRACT, PREPROCESSING_VERSION, validate_serving_contract
from app.services.model_release_manifest import canonical_json_bytes, verify_release_manifest, ManifestVerificationError
from app.services.model_lifecycle import _activation_scopes_overlap


def test_activation_keeps_disjoint_analysis_years_and_replaces_overlaps():
    def release(years):
        return SimpleNamespace(name="model", metadata_json={
            "format": "gee_saved_ensemble", "target_dataset_key": "GEDI_L4D",
            "target_pool": "aboveground_biomass_carbon", "reference_year": 2023,
            "training_bbox": [108, -8.3, 112, -6],
            "inference_contract": {"analysis_years": years},
        })

    assert not _activation_scopes_overlap(release([2023]), release([2026]))
    assert _activation_scopes_overlap(release([2023, 2026]), release([2026]))
    assert _activation_scopes_overlap(release([]), release([2026]))


@pytest.mark.parametrize("algorithm,constructor", [
    ("random_forest", RandomForestRegressor), ("extra_trees", ExtraTreesRegressor),
    ("gradient_boosting", GradientBoostingRegressor),
])
def test_numeric_export_matches_original_estimators_including_threshold_neighbors(algorithm, constructor):
    rng = np.random.default_rng(42)
    x = rng.normal(size=(180, 2)).astype(np.float32)
    y = 20 + x[:, 0] ** 2 * 5 + x[:, 1]
    estimator = constructor(n_estimators=5, max_depth=3, random_state=42).fit(x, y)
    estimators = estimator.estimators_.ravel() if algorithm == "gradient_boosting" else estimator.estimators_
    artifact = {"algorithm": algorithm, "trees": [tree_string(tree, ["blue", "nir"]) for tree in estimators]}
    if algorithm == "gradient_boosting":
        artifact.update(initial_prediction=float(estimator.init_.constant_[0, 0]), learning_rate=estimator.learning_rate)
    boundary = []
    for tree in estimators:
        for feature, threshold in zip(tree.tree_.feature, tree.tree_.threshold):
            if feature >= 0:
                for direction in (-np.inf, np.inf):
                    value = np.nextafter(np.float32(threshold), np.float32(direction))
                    row = np.zeros(2, dtype=np.float32)
                    row[feature] = value
                    boundary.append(row)
    probe = np.vstack([x, boundary])
    predicted = predict_ensemble(json.dumps(artifact).encode(), ["blue", "nir"], probe)
    # Both evaluators perform double-precision accumulation on the same float32
    # input; 1e-12 allows only accumulation roundoff at these target magnitudes.
    np.testing.assert_allclose(predicted, np.maximum(estimator.predict(probe), 0), rtol=1e-12, atol=1e-12)


@pytest.mark.parametrize("tree", [
    "1) root 4 0 0\n2) blue<=1 2 0 4 *\n",  # missing sibling
    "1) root 4 0 0\n2) other<=1 2 0 4 *\n3) other>1 2 0 5 *\n",
    "1) root 4 0 NaN *\n", "1) root 4 0 1 *\n1) root 4 0 2 *\n",
    "1) root 4 0 1 *\n2) blue<=1 2 0 4 *\n3) blue>1 2 0 5 *\n",
])
def test_invalid_ensemble_never_reaches_execution(tree):
    with pytest.raises(ValueError):
        parse_ensemble(json.dumps({"algorithm": "random_forest", "trees": [tree]}).encode(), ["blue"])


def release_fixture():
    features = ["blue"]
    contract = {"provider": "builtin_gee", "preprocessing_version": PREPROCESSING_VERSION,
                "target_pool": "aboveground_biomass_carbon", "target_unit": "Mg C/ha", "feature_names": features,
                "predictors": PREDICTOR_CONTRACT, "training_bbox": [108, -8.3, 112, -6],
                "analysis_years": [2023], "reference_year": 2023, "sample_scale_m": 300,
                "feature_grid": {"crs": "EPSG:4326", "scale_m": 300, "resampling": "nearest"},
                "output_transform": "max(0,prediction)"}
    manifest = {"schema_version": 2, "key_id": "test-only", "artifact_sha256": "a"*64,
        "model": {"name": "test", "version": "2", "model_type": "carbon", "algorithm": "random_forest",
                  "format": "gee_saved_ensemble", "feature_names": features},
        "target": contract["target_pool"], "scope": {"geographic": "Java", "temporal": "2023"},
        "training_data": [{"id": "immutable-data", "sha256": "b"*64}],
        "evaluation_report_sha256": "c"*64, "evaluation_dataset_sha256": "d"*64,
        "toolchain": {"python": "3.11"}, "build": {"id": "build-test", "code_revision": "revision"},
        "inference_contract": contract}
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    manifest["signature"] = {"algorithm": "Ed25519", "value": base64.b64encode(key.sign(canonical_json_bytes(manifest))).decode()}
    settings = SimpleNamespace(model_release_public_keys_json=json.dumps({"test-only": base64.b64encode(public).decode()}))
    return manifest, settings


def test_ensemble_requires_signed_v2_contract_and_rejects_revoked_keys():
    manifest, settings = release_fixture()
    expected = {**manifest["model"], "inference_contract": copy.deepcopy(manifest["inference_contract"])}
    verify_release_manifest(manifest, artifact_sha256="a"*64, expected_model=expected, settings=settings)
    with pytest.raises(ManifestVerificationError, match="not trusted"):
        verify_release_manifest(manifest, artifact_sha256="a"*64, expected_model=expected,
                                settings=SimpleNamespace(model_release_public_keys_json="{}"))
    manifest["inference_contract"]["sample_scale_m"] = 30
    with pytest.raises(ManifestVerificationError, match="contract does not match"):
        verify_release_manifest(manifest, artifact_sha256="a"*64, expected_model=expected, settings=settings)


def test_serving_blocks_grid_mismatch_and_unsupported_hybrid():
    manifest, _ = release_fixture()
    meta = {**manifest["inference_contract"], "inference_contract": manifest["inference_contract"]}
    validate_serving_contract(meta)
    meta["inference_contract"]["feature_grid"]["scale_m"] = 30
    with pytest.raises(ValueError, match="feature grid"):
        validate_serving_contract(meta)
    meta["inference_contract"]["dependencies"] = [{"baseline": "unimplemented"}]
    with pytest.raises(ValueError, match="not supported"):
        validate_serving_contract(meta)


def test_ensemble_csv_evaluation_predicts_artifact_and_rejects_group_overlap(tmp_path):
    from fastapi import HTTPException
    from app.api.routes.admin import _compute_uploaded_model_evaluation
    artifact = tmp_path / "model.ensemble.json"
    artifact.write_text(json.dumps({"algorithm": "random_forest", "trees": ["1) root 10 0 5 *\n"]}))
    raw = ("blue,observed,group_id\n" + "".join(f"{i},{i},site{i}\n" for i in range(10))).encode()
    _, metrics, _ = _compute_uploaded_model_evaluation(raw, artifact, ["blue"], "observed", "group_id",
        {f"training{i}" for i in range(5)}, "carbon", "gee_saved_ensemble")
    assert metrics["mae"] == 2.5
    with pytest.raises(HTTPException) as error:
        _compute_uploaded_model_evaluation(raw, artifact, ["blue"], "observed", "group_id",
            {f"site{i}" for i in range(5)}, "carbon", "gee_saved_ensemble")
    assert error.value.detail["code"] == "evaluation_leakage"


def test_current_evaluation_must_match_signed_report(monkeypatch):
    from fastapi import HTTPException
    from app.services import model_lifecycle
    evaluation = SimpleNamespace(id=2, artifact_sha256="a"*64, dataset_sha256="b"*64,
                                 dataset_storage_path="retained", manifest={}, metrics={"r2": 0.5})
    model = SimpleNamespace(id=1, artifact_sha256="a"*64, release_manifest={"schema_version": 2,
        "evaluation_report_sha256": "c"*64, "evaluation_dataset_sha256": "b"*64})
    result = SimpleNamespace(scalar_one_or_none=lambda: evaluation)
    db = SimpleNamespace(execute=lambda _: result)
    monkeypatch.setattr(model_lifecycle, "artifact_path", lambda _: None)
    monkeypatch.setattr(model_lifecycle.model_evaluation_storage, "verify", lambda *_: True)
    with pytest.raises(HTTPException, match="current evaluation"):
        model_lifecycle.latest_evaluation(db, model)


def test_ensemble_rejects_duplicate_keys_and_excess_tree_budget():
    with pytest.raises(ValueError, match="Duplicate"):
        parse_ensemble(b'{"algorithm":"random_forest","algorithm":"extra_trees","trees":[]}', ["blue"])
    with pytest.raises(ValueError, match="tree count"):
        parse_ensemble(json.dumps({"algorithm": "random_forest", "trees": ["1) root 1 0 1 *\n"]*257}).encode(), ["blue"])
