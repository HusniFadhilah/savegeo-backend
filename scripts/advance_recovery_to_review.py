"""Stage, server-evaluate and submit the user's assigned releases for review.

Uses the normal operator CLI and server evaluation/lifecycle code. Requires the
saved explicit actor assignment and pre-mutation backup. Never records a review
decision and never promotes or activates. Safe to resume at phase boundaries.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from scripts import model_release


def invoke(*arguments):
    previous = sys.argv
    try:
        sys.argv = ["model_release", *map(str, arguments)]
        model_release.main()
    finally:
        sys.argv = previous


def main():
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.db.models.uploaded_model import UploadedModel
    from app.services.model_release_manifest import verify_release_manifest
    from scripts.audit_model_recovery import digest, dump
    root = Path("var/model_recovery")
    settings = get_settings()
    assignment = json.loads((root / "actor_assignment.json").read_text())
    backup = json.loads((root / "backups/latest.json").read_text())
    if settings.app_env != "development" or not backup.get("pg_restore_list_pass") or assignment["backup_sha256"] != backup["sha256"]:
        raise ValueError("Local development actor assignment and inspected backup required")
    importer, evaluator = assignment["importer"]["id"], assignment["evaluator"]["id"]
    if len({importer, evaluator, assignment["reviewer"]["id"], assignment["operator"]["id"]}) != 4:
        raise ValueError("Four distinct assigned actors required")
    results = []
    for card in json.loads((root / "new_builds.json").read_text()):
        packet = root / "release_packets" / card["name"]
        meta_path = packet / "metadata.scope-proposed.json"
        metadata = json.loads(meta_path.read_text())
        signed_path = packet / "manifest.owner-signed.json"
        signed = json.loads(signed_path.read_text())
        verify_release_manifest(signed, artifact_sha256=card["artifact_sha256"], expected_model={
            **signed["model"], "name": card["name"], "inference_contract": metadata["inference_contract"]}, settings=settings)
        artifact = packet / metadata["frozen_ensemble_file"]
        if digest(artifact) != card["artifact_sha256"]:
            raise ValueError("Packet artifact mismatch")
        for name, sha in signed["release_evidence"].items():
            if digest(packet / "evidence" / name) != sha:
                raise ValueError(f"Packet evidence mismatch: {name}")
        with SessionLocal() as db:
            if db.get_bind().url.host not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("Loopback DB only")
            row = db.query(UploadedModel).filter_by(name=card["name"]).one_or_none()
            exists = row is not None
        if not exists:
            invoke("stage-ensemble", "--artifact", artifact, "--metadata", meta_path, "--name", card["name"],
                   "--version", signed["model"]["version"], "--operator-id", importer)
        with SessionLocal() as db:
            row = db.query(UploadedModel).filter_by(name=card["name"]).one()
            if row.artifact_sha256 != card["artifact_sha256"] or row.imported_by != importer or row.version != signed["model"]["version"]:
                raise ValueError("Existing registry identity/importer differs")
            model_id, state = row.id, row.lifecycle_state
        if state == "experimental":
            report = json.loads((packet / "evidence/evaluation_report.json").read_text())
            invoke("evaluate", model_id, "--operator-id", evaluator, "--holdout", packet / "evidence/holdout.csv",
                   "--training-groups", packet / "evidence/training_groups.json",
                   "--dataset-name", f"{card['name']} reserved spatial holdout",
                   "--dataset-source", report["manifest"]["dataset_source"])
        with SessionLocal() as db:
            row = db.get(UploadedModel, model_id)
            state = row.lifecycle_state
            attached = row.release_signature_verified
        if state == "evaluated":
            if not attached:
                invoke("attach", model_id, signed_path, "--operator-id", importer)
            invoke("request-review", model_id, "--operator-id", importer)
        with SessionLocal() as db:
            row = db.get(UploadedModel, model_id)
            result = {"id": row.id, "name": row.name, "lifecycle_state": row.lifecycle_state,
                      "is_active": row.is_active, "is_default": row.is_default,
                      "signature_verified": row.release_signature_verified, "assigned_reviewer": assignment["reviewer"],
                      "review_decision": "not_recorded_by_automation"}
        results.append(result)
        dump(root / "review_queue.json", results)
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
