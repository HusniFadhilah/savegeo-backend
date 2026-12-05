"""Operator tooling for staging, report export, external signing and attachment.

Signing never changes the application trust store. Keep the private key in the
release owner's environment, outside the repository and API/worker containers.
All DB mutations require --operator-id and are audited; no action activates.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
from pathlib import Path

from app.services.model_release_manifest import canonical_json_bytes, parse_manifest_bytes


def read_regular(path, limit):
    if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
        raise ValueError("Symlink source is not allowed")
    if not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError("Missing or oversized source")
    return path.read_bytes()


def write_new(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    stage = commands.add_parser("stage-ensemble")
    stage.add_argument("--artifact", type=Path, required=True)
    stage.add_argument("--metadata", type=Path, required=True)
    stage.add_argument("--name", required=True, help="New immutable release identity")
    stage.add_argument("--version", required=True)
    stage.add_argument("--operator-id", type=int, required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("model_id", type=int)
    prepare.add_argument("--key-id", required=True)
    prepare.add_argument("--build-id", required=True)
    prepare.add_argument("--code-revision", required=True)
    prepare.add_argument("--training-data", type=Path, required=True, help="JSON immutable references with hashes")
    prepare.add_argument("--output", type=Path, required=True)
    sign = commands.add_parser("sign")
    sign.add_argument("manifest", type=Path)
    sign.add_argument("--private-key", type=Path, required=True, help="Release-owned Ed25519 PKCS8 or OpenSSH key; never uploaded")
    sign.add_argument("--output", type=Path, required=True)
    attach = commands.add_parser("attach")
    attach.add_argument("model_id", type=int)
    attach.add_argument("manifest", type=Path)
    attach.add_argument("--operator-id", type=int, required=True)
    evaluate = commands.add_parser("evaluate", help="Delegated server evaluation under an explicitly assigned real operator")
    evaluate.add_argument("model_id", type=int)
    evaluate.add_argument("--operator-id", type=int, required=True)
    evaluate.add_argument("--holdout", type=Path, required=True)
    evaluate.add_argument("--training-groups", type=Path, required=True)
    evaluate.add_argument("--dataset-name", required=True)
    evaluate.add_argument("--dataset-source", required=True)
    request = commands.add_parser("request-review")
    request.add_argument("model_id", type=int)
    request.add_argument("--operator-id", type=int, required=True)
    args = parser.parse_args()
    if args.action == "sign":
        from cryptography.hazmat.primitives.serialization import load_pem_private_key, load_ssh_private_key, Encoding, PublicFormat
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from types import SimpleNamespace
        from app.services.model_release_manifest import verify_release_manifest
        manifest = parse_manifest_bytes(read_regular(args.manifest, 256 * 1024))
        if "signature" in manifest:
            raise ValueError("Refusing to re-sign an existing signature")
        key_raw = read_regular(args.private_key, 16 * 1024)
        loader = load_ssh_private_key if key_raw.startswith(b"-----BEGIN OPENSSH PRIVATE KEY-----") else load_pem_private_key
        key = loader(key_raw, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("Ed25519 release key required")
        manifest["signature"] = {"algorithm": "Ed25519", "value": base64.b64encode(key.sign(canonical_json_bytes(manifest))).decode("ascii")}
        # Check structure and cryptographic consistency in this offline process;
        # this local check does not add its key to any deployment's trust store.
        public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        verify_release_manifest(manifest, artifact_sha256=manifest["artifact_sha256"], expected_model=manifest["model"],
            settings=SimpleNamespace(model_release_public_keys_json=json.dumps({manifest["key_id"]: base64.b64encode(public).decode("ascii")})))
        write_new(args.output, canonical_json_bytes(manifest))
        print("Signed manifest written; trust-store configuration and review remain separate.")
        return

    from app.core.config import get_settings
    from app.core.security import admin_has_permission
    from app.db.models.admin_user import AdminUser
    from app.db.models.audit_log import AuditLog
    from app.db.models.uploaded_model import UploadedModel
    from app.db.session import SessionLocal
    from app.services.model_lifecycle import latest_evaluation
    from app.services.model_release_manifest import evaluation_report, verify_release_manifest
    from app.services.carbon_saved_models import validate_serving_contract
    settings = get_settings()
    with SessionLocal() as db:
        actor = None
        if args.action in {"stage-ensemble", "attach", "evaluate", "request-review"}:
            actor = db.get(AdminUser, args.operator_id)
            if actor is None or not actor.is_active or not admin_has_permission(actor, "model.write"):
                raise ValueError("Active model.write operator required")
        if args.action == "stage-ensemble":
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,180}", args.name) or len(args.version) > 50:
                raise ValueError("Invalid release identity")
            if db.query(UploadedModel).filter_by(name=args.name).first():
                raise ValueError("Existing immutable name; choose a new release identity")
            meta = json.loads(read_regular(args.metadata, 256 * 1024))
            raw = read_regular(args.artifact, 32 * 1024 * 1024)
            from app.inference.safe_ensemble import parse_ensemble
            artifact, _ = parse_ensemble(raw, meta.get("feature_names", []))
            validate_serving_contract(meta)
            sha = hashlib.sha256(raw).hexdigest()
            filename = f"{args.name}_{sha[:16]}.ensemble.json"
            target = settings.model_staging_path.resolve() / filename
            write_new(target, raw)
            meta.update(format="gee_saved_ensemble", method="saved_reference_ensemble", model_name=args.name,
                        frozen_ensemble_file=filename, artifact_sha256=sha, provenance_status="reimport_requires_signed_review")
            row = UploadedModel(name=args.name, display_name=meta.get("display_name") or args.name, version=args.version, model_type="carbon",
                algorithm=artifact["algorithm"], filename=filename, filepath=str(target), file_size_kb=len(raw)/1024,
                feature_names=meta["feature_names"], artifact_sha256=sha, metadata_json=meta,
                imported_by=actor.id, is_active=False, is_default=False, lifecycle_state="experimental")
            db.add(row)
            db.flush()
            db.add(AuditLog(admin_user_id=actor.id, action="model.recovery.stage", resource_type="uploaded_model",
                            resource_id=str(row.id), detail={"artifact_sha256": sha, "historical_uploader": "unknown"}))
            db.commit()
            print(f"Staged model ID {row.id}; independent evaluation required.")
            return
        row = db.query(UploadedModel).filter_by(id=args.model_id).with_for_update().one()
        if args.action == "request-review":
            from app.services.model_lifecycle import request_review
            request_review(db, row, actor.id)
            print(f"Model {row.id} awaits the assigned independent reviewer's decision.")
            return
        if args.action == "evaluate":
            import asyncio
            import io
            from starlette.datastructures import UploadFile
            from app.api.routes.admin import admin_model_evaluate
            result = asyncio.run(admin_model_evaluate(row.id,
                file=UploadFile(io.BytesIO(read_regular(args.holdout, 32 * 1024 * 1024)), filename=args.holdout.name),
                dataset_name=args.dataset_name, target_column="observed", target_unit=(row.metadata_json or {})["target_unit"],
                training_groups_json=read_regular(args.training_groups, 1_000_000).decode("utf-8"),
                group_column="group_id", split_method="spatial_holdout", dataset_source=args.dataset_source,
                admin=actor, db=db))
            db.add(AuditLog(admin_user_id=actor.id, action="model.recovery.evaluation_delegated", resource_type="uploaded_model",
                            resource_id=str(row.id), detail={"execution_channel": "operator_cli", "human_review": False,
                                "authorization": "explicit user-assigned evaluator", "evaluation_id": result["evaluation_id"]}))
            db.commit()
            print(json.dumps(result, default=str))
            return
        if row.lifecycle_state not in {"experimental", "evaluated"} or row.is_active or row.is_default:
            raise ValueError("Only inactive experimental/evaluated versions may receive a release manifest")
        evaluation = latest_evaluation(db, row)
        report = evaluation_report(row, evaluation)
        report_sha = hashlib.sha256(canonical_json_bytes(report)).hexdigest()
        if args.action == "prepare":
            meta = row.metadata_json or {}
            contract = meta.get("inference_contract")
            if not isinstance(contract, dict):
                raise ValueError("Reviewed inference contract must be supplied before preparing a release")
            manifest = {"schema_version": 2, "key_id": args.key_id, "artifact_sha256": row.artifact_sha256,
                "model": {"name": row.name, "version": row.version, "model_type": row.model_type,
                          "algorithm": row.algorithm, "format": meta.get("format"), "feature_names": row.feature_names},
                "target": contract["target_pool"], "scope": {"geographic": json.dumps(contract["training_bbox"]),
                          "temporal": json.dumps({"analysis_years": contract["analysis_years"],
                              "reference_year": contract["reference_year"],
                              "temporal_extrapolation": contract.get("temporal_extrapolation")})}, "inference_contract": contract,
                "training_data": json.loads(read_regular(args.training_data, 128 * 1024)),
                "evaluation_report_sha256": report_sha, "evaluation_dataset_sha256": evaluation.dataset_sha256,
                "toolchain": meta.get("toolchain", {}), "build": {"id": args.build_id, "code_revision": args.code_revision}}
            if meta.get("release_evidence"):
                manifest["release_evidence"] = meta["release_evidence"]
            write_new(args.output, canonical_json_bytes(manifest))
            write_new(Path(f"{args.output}.evaluation.json"), canonical_json_bytes(report))
            print("Unsigned manifest and exact evaluation report exported for release-owner review.")
            return
        manifest = parse_manifest_bytes(read_regular(args.manifest, 256 * 1024))
        if manifest.get("schema_version") != 2 or manifest.get("evaluation_report_sha256") != report_sha or manifest.get("evaluation_dataset_sha256") != evaluation.dataset_sha256:
            raise ValueError("Signed manifest must bind the exact retained evaluation")
        if (row.metadata_json or {}).get("format") == "onnx" and not (row.metadata_json or {}).get("inference_contract"):
            # The signed release owner supplies the missing contract; attaching
            # it is audited and invalidates approval before any new review.
            row.metadata_json = {**row.metadata_json, "inference_contract": manifest["inference_contract"]}
        verified = verify_release_manifest(manifest, artifact_sha256=row.artifact_sha256, expected_model={
            "name": row.name, "version": row.version, "model_type": row.model_type, "algorithm": row.algorithm,
            "format": (row.metadata_json or {}).get("format"), "feature_names": row.feature_names,
            "inference_contract": (row.metadata_json or {}).get("inference_contract")})
        row.release_manifest = manifest
        row.release_manifest_sha256 = verified.manifest_sha256
        row.release_signing_key_id = verified.key_id
        row.release_signature_verified = True
        row.metadata_json = {**row.metadata_json, "release_target": manifest["target"], "release_scope": manifest["scope"],
                             "release_scope_status": "signed_by_release_owner"}
        row.approved_by = row.approved_at = row.approval_digest = None
        db.add(AuditLog(admin_user_id=actor.id, action="model.release.attach", resource_type="uploaded_model",
                       resource_id=str(row.id), detail={"manifest_sha256": verified.manifest_sha256, "key_id": verified.key_id}))
        db.commit()
        print("Signature attached; independent lifecycle review is still required.")


if __name__ == "__main__":
    main()
