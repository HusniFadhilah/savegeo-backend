"""Verification for independently signed model release manifests.

The application has public verification keys only. Signing remains in the trusted
build/release system; an uploaded artifact or adjacent hash sidecar cannot create
its own trust.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MAX_MANIFEST_BYTES = 256 * 1024


class ManifestVerificationError(ValueError):
    """A release manifest is missing, malformed, untrusted, or mismatched."""


@dataclass(frozen=True)
class VerifiedReleaseManifest:
    manifest: dict[str, Any]
    manifest_sha256: str
    key_id: str


def canonical_json_bytes(value: dict[str, Any]) -> bytes:
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ManifestVerificationError("Release manifest is not canonical JSON data") from exc


def manifest_sha256(manifest: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json_bytes(manifest)).hexdigest()


def parse_manifest_bytes(raw: bytes) -> dict[str, Any]:
    if not raw or len(raw) > _MAX_MANIFEST_BYTES:
        raise ManifestVerificationError("Release manifest must be between 1 byte and 256 KiB")
    def object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ManifestVerificationError("Release manifest contains a duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=object_without_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestVerificationError("Release manifest must be valid UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise ManifestVerificationError("Release manifest must be a JSON object")
    # Reject non-standard NaN/Infinity accepted by Python's JSON parser.
    canonical_json_bytes(value)
    return value


def _trusted_public_keys(settings: Any) -> dict[str, Ed25519PublicKey]:
    raw = settings.model_release_public_keys_json
    try:
        encoded_keys = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ManifestVerificationError("Trusted model release public keys are not valid JSON") from exc
    if not isinstance(encoded_keys, dict):
        raise ManifestVerificationError("Trusted model release public keys must be a JSON object")
    keys: dict[str, Ed25519PublicKey] = {}
    for key_id, encoded in encoded_keys.items():
        if not isinstance(key_id, str) or not key_id or not isinstance(encoded, str):
            raise ManifestVerificationError("Trusted model release key entries are malformed")
        try:
            public_bytes = base64.b64decode(encoded, validate=True)
            if len(public_bytes) != 32:
                raise ValueError("Ed25519 public keys are exactly 32 bytes")
            keys[key_id] = Ed25519PublicKey.from_public_bytes(public_bytes)
        except (binascii.Error, ValueError) as exc:
            raise ManifestVerificationError(f"Trusted model release key {key_id!r} is malformed") from exc
    return keys


def _required_digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise ManifestVerificationError(f"Release manifest field {field!r} must be a lowercase SHA-256 digest")
    return value


def verify_release_manifest(
    manifest: dict[str, Any],
    *,
    artifact_sha256: str,
    expected_model: dict[str, Any],
    settings: Any | None = None,
) -> VerifiedReleaseManifest:
    """Verify signature, trusted key, artifact digest, and registered model identity.

    Required manifest fields bind model identity and format, an explicit target and
    geographic/temporal scope, training-data references, evaluation-report digest,
    and toolchain versions. Hash sidecars are never consulted here.
    """
    if manifest.get("schema_version") not in {1, 2}:
        raise ManifestVerificationError("Unsupported release manifest schema version")
    key_id = manifest.get("key_id")
    if not isinstance(key_id, str) or not key_id:
        raise ManifestVerificationError("Release manifest key_id is required")
    manifest_artifact_digest = _required_digest(manifest.get("artifact_sha256"), "artifact_sha256")
    if not _SHA256.fullmatch(artifact_sha256) or manifest_artifact_digest != artifact_sha256:
        raise ManifestVerificationError("Release manifest does not match the artifact SHA-256")

    model = manifest.get("model")
    if not isinstance(model, dict):
        raise ManifestVerificationError("Release manifest model context is required")
    for field in ("name", "version", "model_type", "algorithm", "format"):
        value = model.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ManifestVerificationError(f"Release manifest model.{field} is required")
        expected = expected_model.get(field)
        if expected is not None and value != expected:
            raise ManifestVerificationError(f"Release manifest model.{field} does not match the registry")
    if len(model["name"]) > 255 or not re.fullmatch(r"[A-Za-z0-9._-]+", model["name"]):
        raise ManifestVerificationError("Release manifest model.name must be a safe registry slug")
    if model.get("format") not in {"onnx", "gee_saved_ensemble"}:
        raise ManifestVerificationError("Unsupported model release format")
    if model.get("format") == "gee_saved_ensemble" and manifest.get("schema_version") != 2:
        raise ManifestVerificationError("Ensemble releases require manifest schema 2")
    if model.get("model_type") not in {"carbon", "vegetation", "landcover"}:
        raise ManifestVerificationError("Release manifest model_type is unsupported")
    features = model.get("feature_names")
    expected_features = expected_model.get("feature_names")
    if (not isinstance(features, list) or not features
            or not all(isinstance(item, str) and item for item in features)
            or len(set(features)) != len(features)):
        raise ManifestVerificationError("Release manifest model.feature_names must be a non-empty unique string array")
    if expected_features is not None and features != expected_features:
        raise ManifestVerificationError("Release manifest input schema does not match the registry")
    if manifest.get("schema_version") == 2:
        contract = manifest.get("inference_contract")
        required_contract = {"provider", "preprocessing_version", "target_pool", "target_unit",
                             "predictors", "training_bbox", "analysis_years", "reference_year",
                             "sample_scale_m", "output_transform"}
        if not isinstance(contract, dict) or not required_contract.issubset(contract):
            raise ManifestVerificationError("Complete inference_contract is required")
        if contract.get("feature_names") != features:
            raise ManifestVerificationError("Contract feature order does not match model")
        if expected_model.get("inference_contract") is not None and contract != expected_model["inference_contract"]:
            raise ManifestVerificationError("Inference contract does not match registry")
        for field in ("provider", "preprocessing_version", "target_pool", "target_unit", "output_transform"):
            if not isinstance(contract[field], str) or not contract[field].strip():
                raise ManifestVerificationError(f"Contract {field} is required")
        if manifest.get("target") != contract["target_pool"]:
            raise ManifestVerificationError("Manifest target does not match contract")
        bbox, years = contract["training_bbox"], contract["analysis_years"]
        import math
        if (not isinstance(bbox, list) or len(bbox) != 4
                or not all(type(v) in (int, float) and math.isfinite(v) for v in bbox)
                or not -180 <= bbox[0] < bbox[2] <= 180 or not -90 <= bbox[1] < bbox[3] <= 90):
            raise ManifestVerificationError("Invalid contract bbox")
        if not isinstance(years, list) or not years or any(type(y) is not int or not 1984 <= y <= 2200 for y in years):
            raise ManifestVerificationError("Explicit permitted analysis years are required")
        if not isinstance(contract["predictors"], dict) or not contract["predictors"]:
            raise ManifestVerificationError("Predictor product/preprocessing descriptors are required")
        if type(contract["sample_scale_m"]) not in (int, float) or not math.isfinite(contract["sample_scale_m"]) or contract["sample_scale_m"] <= 0:
            raise ManifestVerificationError("Invalid contract sampling resolution")
        build = manifest.get("build")
        if not isinstance(build, dict) or not all(isinstance(build.get(k), str) and build[k].strip() for k in ("id", "code_revision")):
            raise ManifestVerificationError("Build identity and code revision are required")
        _required_digest(manifest.get("evaluation_dataset_sha256"), "evaluation_dataset_sha256")

    if not isinstance(manifest.get("target"), str) or not manifest["target"].strip():
        raise ManifestVerificationError("Release manifest target is required")
    scope = manifest.get("scope")
    if not isinstance(scope, dict) or not all(
        isinstance(scope.get(field), str) and scope[field].strip()
        for field in ("geographic", "temporal")
    ):
        raise ManifestVerificationError("Release manifest geographic and temporal scope are required")
    training_data = manifest.get("training_data")
    if not isinstance(training_data, list) or not training_data:
        raise ManifestVerificationError("Release manifest training_data references are required")
    for index, reference in enumerate(training_data):
        if not isinstance(reference, dict) or not any(
            isinstance(reference.get(field), str) and reference[field].strip()
            for field in ("id", "uri")
        ):
            raise ManifestVerificationError(f"Release manifest training_data[{index}] needs an immutable id or URI")
        if "sha256" in reference:
            _required_digest(reference["sha256"], f"training_data[{index}].sha256")
    _required_digest(manifest.get("evaluation_report_sha256"), "evaluation_report_sha256")
    release_evidence = manifest.get("release_evidence")
    if release_evidence is not None:
        if not isinstance(release_evidence, dict) or not release_evidence:
            raise ManifestVerificationError("Release evidence must map evidence names to SHA-256 digests")
        for name, sha in release_evidence.items():
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,180}", name):
                raise ManifestVerificationError("Invalid release evidence name")
            _required_digest(sha, f"release_evidence.{name}")
    toolchain = manifest.get("toolchain")
    if not isinstance(toolchain, dict) or not toolchain or not all(
        isinstance(key, str) and isinstance(value, str) and value.strip()
        for key, value in toolchain.items()
    ):
        raise ManifestVerificationError("Release manifest toolchain versions are required")

    signature = manifest.get("signature")
    if not isinstance(signature, dict) or signature.get("algorithm") != "Ed25519":
        raise ManifestVerificationError("Release manifest must have an Ed25519 signature")
    encoded_signature = signature.get("value")
    if not isinstance(encoded_signature, str):
        raise ManifestVerificationError("Release manifest signature value is required")
    try:
        signature_bytes = base64.b64decode(encoded_signature, validate=True)
    except binascii.Error as exc:
        raise ManifestVerificationError("Release manifest signature is malformed") from exc

    if settings is None:
        from app.core.config import get_settings

        settings = get_settings()
    key = _trusted_public_keys(settings).get(key_id)
    if key is None:
        raise ManifestVerificationError(f"Release signing key {key_id!r} is not trusted by this deployment")
    unsigned = {name: value for name, value in manifest.items() if name != "signature"}
    try:
        key.verify(signature_bytes, canonical_json_bytes(unsigned))
    except InvalidSignature as exc:
        raise ManifestVerificationError("Release manifest signature verification failed") from exc

    return VerifiedReleaseManifest(
        manifest=manifest,
        manifest_sha256=manifest_sha256(manifest),
        key_id=key_id,
    )


def verify_registered_model_release(model: Any, *, settings: Any | None = None) -> bool:
    """Re-verify a stored release signature and all persisted registry bindings."""
    manifest = getattr(model, "release_manifest", None)
    if not getattr(model, "release_signature_verified", False) or not isinstance(manifest, dict):
        return False
    try:
        verified = verify_release_manifest(
            manifest,
            artifact_sha256=getattr(model, "artifact_sha256", None) or "",
            expected_model={
                "name": getattr(model, "name", None),
                "version": getattr(model, "version", None),
                "model_type": getattr(model, "model_type", None),
                "algorithm": getattr(model, "algorithm", None),
                "format": (getattr(model, "metadata_json", None) or {}).get("format"),
                "feature_names": getattr(model, "feature_names", None) or [],
                "inference_contract": (getattr(model, "metadata_json", None) or {}).get("inference_contract"),
            },
            settings=settings,
        )
    except ManifestVerificationError:
        return False
    metadata = model.metadata_json or {}
    return (
        verified.manifest_sha256 == getattr(model, "release_manifest_sha256", None)
        and verified.key_id == getattr(model, "release_signing_key_id", None)
        and metadata.get("release_target") == manifest.get("target")
        and metadata.get("release_scope") == manifest.get("scope")
        and (manifest.get("schema_version") != 2 or metadata.get("inference_contract") == manifest.get("inference_contract"))
        and ("release_evidence" not in manifest or metadata.get("release_evidence") == manifest["release_evidence"])
    )


def evaluation_report(model, evaluation) -> dict:
    """Stable report bytes signed by release owners, independently of DB row IDs."""
    return {"schema": "savegeo-evaluation-report/v1", "artifact_sha256": model.artifact_sha256,
            "dataset_sha256": evaluation.dataset_sha256, "manifest": evaluation.manifest,
            "metrics": evaluation.metrics}
