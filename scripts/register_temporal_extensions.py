"""Stage, evaluate, sign, attach and queue the 2026 exploratory releases.

The owner key is read locally for signing and is never copied or printed.
This script stops at review_pending; a separate assigned reviewer decision is
required before promotion or activation.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from scripts.audit_model_recovery import digest
from scripts.model_release import main as model_release_main


def invoke(arguments: list[str]):
    sys.argv = ["scripts.model_release", *arguments]
    model_release_main()


def main():
    from app.core.config import get_settings
    from app.core.security import admin_has_permission
    from app.db.models.admin_user import AdminUser
    from app.db.models.uploaded_model import UploadedModel
    from app.db.session import SessionLocal

    settings = get_settings()
    if settings.app_env != "development":
        raise ValueError("Only local development registry may be changed")
    prepared = json.loads(Path("var/model_recovery/temporal_extensions/prepared.json").read_text(encoding="utf-8"))
    backup = json.loads(Path("var/model_recovery/backups/latest.json").read_text(encoding="utf-8"))
    if (not backup.get("pg_restore_list_pass") or digest(Path(backup["path"])) != backup["sha256"]
            or backup["bytes"] <= 0):
        raise ValueError("Inspected pre-release backup required")
    key_path = Path(r"C:\Users\ACER\.ssh\id_ed25519")
    if not key_path.is_file() or key_path.is_symlink():
        raise ValueError("Previously designated local owner key is unavailable or unsafe")
    with SessionLocal() as db:
        if db.get_bind().url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Only loopback registry is permitted")
        users = {u.username: u for u in db.query(AdminUser).filter(AdminUser.id.in_([73, 206])).all()}
        if (set(users) != {"UNDIP-LEN", "super_admin"}
                or any(not user.is_active or not admin_has_permission(user, "model.write") for user in users.values())):
            raise ValueError("Assigned importer and evaluator must remain active model.write accounts")

    for item in prepared:
        root = Path("var/model_recovery/temporal_extensions") / item["name"]
        signed = root / "manifest.owner-signed.json"
        if signed.exists():
            raise FileExistsError(f"Refusing to overwrite signed release: {signed}")
        with SessionLocal() as db:
            row = db.query(UploadedModel).filter_by(name=item["name"]).one_or_none()
            if row is None:
                model_id = None
            else:
                if (row.artifact_sha256 != item["artifact_sha256"] or row.imported_by != 73
                        or row.lifecycle_state not in {"experimental", "evaluated"} or row.is_active):
                    raise ValueError("Existing release identity has unexpected registry state")
                model_id = row.id
        if model_id is None:
            invoke(["stage-ensemble", "--artifact", item["artifact"], "--metadata", item["metadata"],
                    "--name", item["name"], "--version", item["version"], "--operator-id", "73"])
            with SessionLocal() as db:
                row = db.query(UploadedModel).filter_by(name=item["name"]).one()
                model_id = row.id
        invoke(["evaluate", str(model_id), "--operator-id", "206", "--holdout", item["holdout"],
                "--training-groups", item["training_groups"], "--dataset-name", item["dataset_name"],
                "--dataset-source", item["dataset_source"]])
        invoke(["prepare", str(model_id), "--key-id", item["key_id"], "--build-id", item["build_id"],
                "--code-revision", item["code_revision"], "--training-data", item["training_data"],
                "--output", str(root / "manifest.owner-draft.json")])
        invoke(["sign", str(root / "manifest.owner-draft.json"), "--private-key", str(key_path),
                "--output", str(signed)])
        invoke(["attach", str(model_id), str(signed), "--operator-id", "73"])
        invoke(["request-review", str(model_id), "--operator-id", "73"])
        print(json.dumps({"id": model_id, "name": item["name"], "state": "review_pending",
                          "artifact_sha256": item["artifact_sha256"],
                          "manifest_sha256": digest(signed), "reviewer_account": "SavegeoGeospatial"}), flush=True)


if __name__ == "__main__":
    main()
