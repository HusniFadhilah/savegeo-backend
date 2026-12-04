import base64
import json
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.services.model_release_manifest import (
    ManifestVerificationError,
    canonical_json_bytes,
    manifest_sha256,
    verify_registered_model_release,
    verify_release_manifest,
)


def _signed_release():
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    manifest = {
        "schema_version": 1,
        "key_id": "release-2026-a",
        "artifact_sha256": "a" * 64,
        "model": {
            "name": "carbon-test",
            "version": "1.2.0",
            "model_type": "carbon",
            "algorithm": "ridge",
            "format": "onnx",
            "feature_names": ["b2", "b3"],
        },
        "target": "aboveground_carbon_density",
        "scope": {"geographic": "Indonesia", "temporal": "2023-2025"},
        "training_data": [{"id": "dataset-immutable-7", "sha256": "b" * 64}],
        "evaluation_report_sha256": "c" * 64,
        "toolchain": {"python": "3.11.8", "onnx": "1.18.0"},
    }
    manifest["signature"] = {
        "algorithm": "Ed25519",
        "value": base64.b64encode(private_key.sign(canonical_json_bytes(manifest))).decode("ascii"),
    }
    settings = SimpleNamespace(model_release_public_keys_json=json.dumps({
        "release-2026-a": base64.b64encode(public_key).decode("ascii")
    }))
    expected = {
        "name": "carbon-test",
        "version": "1.2.0",
        "model_type": "carbon",
        "algorithm": "ridge",
        "format": "onnx",
        "feature_names": ["b2", "b3"],
    }
    return manifest, settings, expected


def test_signed_release_manifest_binds_hash_scope_training_and_toolchain():
    manifest, settings, expected = _signed_release()
    verified = verify_release_manifest(
        manifest, artifact_sha256="a" * 64, expected_model=expected, settings=settings
    )
    assert verified.key_id == "release-2026-a"
    assert verified.manifest_sha256 == manifest_sha256(manifest)


@pytest.mark.parametrize(
    ("artifact_sha256", "expected_model"),
    [
        ("d" * 64, None),
        ("a" * 64, {"name": "different-model"}),
    ],
)
def test_signed_manifest_rejects_artifact_or_registry_mismatch(artifact_sha256, expected_model):
    manifest, settings, expected = _signed_release()
    with pytest.raises(ManifestVerificationError):
        verify_release_manifest(
            manifest,
            artifact_sha256=artifact_sha256,
            expected_model=expected_model or {**expected, "name": "different-model"},
            settings=settings,
        )


def test_signed_manifest_rejects_untrusted_key_and_tampered_scope():
    manifest, settings, expected = _signed_release()
    no_trusted_keys = SimpleNamespace(model_release_public_keys_json="{}")
    with pytest.raises(ManifestVerificationError, match="not trusted"):
        verify_release_manifest(manifest, artifact_sha256="a" * 64, expected_model=expected, settings=no_trusted_keys)

    manifest["scope"]["geographic"] = "Worldwide"
    with pytest.raises(ManifestVerificationError, match="signature verification failed"):
        verify_release_manifest(manifest, artifact_sha256="a" * 64, expected_model=expected, settings=settings)


def test_registered_release_rechecks_signature_and_persisted_context():
    manifest, settings, expected = _signed_release()
    verified = verify_release_manifest(manifest, artifact_sha256="a" * 64, expected_model=expected, settings=settings)
    model = SimpleNamespace(
        release_manifest=manifest,
        release_signature_verified=True,
        release_manifest_sha256=verified.manifest_sha256,
        release_signing_key_id=verified.key_id,
        artifact_sha256="a" * 64,
        name=expected["name"],
        version=expected["version"],
        model_type=expected["model_type"],
        algorithm=expected["algorithm"],
        feature_names=expected["feature_names"],
        metadata_json={"format": "onnx", "release_target": manifest["target"], "release_scope": manifest["scope"]},
    )
    assert verify_registered_model_release(model, settings=settings)
    model.metadata_json["release_scope"] = {"geographic": "Worldwide", "temporal": "2023-2025"}
    assert not verify_registered_model_release(model, settings=settings)
