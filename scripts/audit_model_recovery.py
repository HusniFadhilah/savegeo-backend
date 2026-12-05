"""Read-only inventory of historical experiments and the local registry.

Never imports historical code or deserializes Python model objects. Artifacts
are identified by streamed SHA-256; reported metrics remain explicitly declared.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def sanitize(value):
    import math
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: sanitize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    return value


def read_json(path):
    try:
        if path.stat().st_size > 4 * 1024 * 1024:
            return {"audit_note": "metadata exceeds 4 MiB; not parsed"}
        return sanitize(json.loads(path.read_text(encoding="utf-8-sig")))
    except (ValueError, OSError):
        return {"audit_note": "invalid or unavailable JSON"}


def dump(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sanitize(value), indent=2, ensure_ascii=False, allow_nan=False, default=str), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("historical_root", type=Path)
    parser.add_argument("--output", type=Path, default=Path("var/model_recovery"))
    args = parser.parse_args()
    root, output = args.historical_root.resolve(), args.output.resolve()
    if output.is_relative_to(root):
        raise ValueError("Historical source must stay read-only")
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.db.models.uploaded_model import UploadedModel, UploadedModelEvaluation, UploadedModelReview
    from sqlalchemy import text
    settings = get_settings()
    records = []
    with SessionLocal() as db:
        # Refuse non-loopback DBs before reading model/operator provenance.
        host = db.get_bind().url.host
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Inventory CLI permits loopback databases only")
        environment = {"scope": "local only", "db_host": host,
                       "migration": db.execute(text("select version_num from alembic_version")).scalars().all(),
                       "trusted_public_key_count": len(json.loads(settings.model_release_public_keys_json))}
        for row in db.query(UploadedModel).order_by(UploadedModel.id).all():
            item = {column.name: getattr(row, column.name) for column in UploadedModel.__table__.columns}
            path = Path(row.filepath)
            item["file_exists"] = path.is_file() and not path.is_symlink()
            item["actual_sha256"] = digest(path) if item["file_exists"] else None
            item["hash_matches"] = bool(row.artifact_sha256 and row.artifact_sha256 == item["actual_sha256"])
            item["evaluations"] = [{"id": e.id, "artifact_sha256": e.artifact_sha256,
                "dataset_sha256": e.dataset_sha256, "manifest": e.manifest, "metrics": e.metrics,
                "evaluated_by": e.evaluated_by} for e in db.query(UploadedModelEvaluation).filter_by(model_id=row.id).all()]
            item["reviews"] = [{"decision": r.decision, "reviewer_id": r.reviewer_id,
                "artifact_sha256": r.artifact_sha256} for r in db.query(UploadedModelReview).filter_by(model_id=row.id).all()]
            item["decision"] = "requires_evidence_and_independent_review"
            records.append(item)
    files, summaries, script_warnings = [], {}, []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root).as_posix()
        if path.suffix.lower() in {".pkl", ".pickle", ".joblib", ".onnx", ".json", ".parquet", ".csv", ".py", ".md", ".txt"}:
            files.append({"path": relative, "bytes": path.stat().st_size, "sha256": digest(path),
                          "format": path.suffix.lower(), "loaded_as_code_or_pickle": False})
        if path.suffix == ".json" and (path.parent.name == "models" or path.name.startswith("best_models")):
            summaries[relative] = read_json(path)
        if path.suffix == ".py":
            source = path.read_text(encoding="utf-8-sig", errors="replace")
            hits = [token for token in ("joblib.load", "pickle.load", "is_active=True", "register_to_production", "shutil.copy") if token in source]
            if hits:
                script_warnings.append({"path": relative, "tokens": hits, "executed": False})
    dump(output / "environment.json", environment)
    dump(output / "registry.json", records)
    dump(output / "historical_files.json", files)
    dump(output / "historical_metadata.json", summaries)
    dump(output / "unsafe_script_references.json", script_warnings)
    training_sources = list((root.parent / "training").rglob("*.py")) + [root.parent / "carbon_dataset_registry.py"]
    dump(output / "training_code_inventory.json", [{"path": str(p), "sha256": digest(p), "executed": False}
                                                   for p in training_sources if p.is_file() and not p.is_symlink()])
    compatibility = []
    for row in records:
        meta = row.get("metadata_json") or {}
        source_key = meta.get("target_dataset_key") or meta.get("target_dataset") or meta.get("reference_dataset")
        reasons = []
        if Path(row["filename"]).suffix in {".pkl", ".pickle", ".joblib"}:
            reasons.append("Python object serialization: quarantined, offline conversion/rebuild required")
        if source_key == "WCMC" or "wcmc" in row["name"].lower():
            reasons.append("Historical WCMC target labeled AGB conflicts with current combined AGB+BGB semantics")
        if source_key == "OPENLANDMAP_SOC":
            reasons.append("Legacy encoded SOC concentration cannot serve Mg C/ha stock")
        if any(token in row["name"].lower() for token in ("neighborhood", "glcm", "s2_dem", "seasonal")):
            reasons.append("Historical Sentinel-2 feature contract must be reproduced, not replaced by Landsat adapter")
        if not row["evaluations"]:
            reasons.append("No current registry evaluation for exact artifact")
        if not row["release_signature_verified"]:
            reasons.append("No trusted signed release")
        compatibility.append({"model_id": row["id"], "name": row["name"], "artifact_sha256": row["actual_sha256"],
            "feature_names": row["feature_names"], "metadata": meta, "decision": "blocked_pending_recovery_evidence",
            "reasons": reasons, "byte_duplicate_ids": [other["id"] for other in records
                if other["id"] != row["id"] and other["actual_sha256"] == row["actual_sha256"]]})
    dump(output / "compatibility_matrix.json", compatibility)
    # Exact byte identity is evidence; a similar stem is only a search hint.
    by_hash = {}
    for item in files:
        by_hash.setdefault(item["sha256"], []).append(item["path"])
    links = [{"model_id": row["id"], "name": row["name"], "exact_historical_matches": by_hash.get(row["actual_sha256"], []),
              "filename_hints_not_provenance": [f["path"] for f in files if Path(f["path"]).name == row["filename"]]}
             for row in records]
    dump(output / "artifact_links.json", links)
    metrics = []
    for path in root.rglob("*metrics*.csv"):
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                metrics.append({"source": path.relative_to(root).as_posix(), "evidence": "historically_reported_not_recomputed", **row})
    dump(output / "declared_metrics.json", metrics)
    # Bundle available non-executable AGB alternatives; no signing/registration.
    from app.inference.safe_ensemble import parse_ensemble
    bundles = []
    for row in records:
        meta = row.get("metadata_json") or {}
        if meta.get("method") != "saved_reference_ensemble" or meta.get("target_pool") != "aboveground_biomass_carbon" or not row["hash_matches"]:
            continue
        source = Path(row["filepath"])
        raw = source.read_bytes()
        artifact, trees = parse_ensemble(raw, row["feature_names"])
        folder = output / "candidates" / row["name"]
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "artifact.ensemble.json").write_bytes(raw)
        dump(folder / "metadata.json", meta)
        summary = {"model_id": row["id"], "name": row["name"], "artifact_sha256": row["actual_sha256"],
                   "algorithm": artifact["algorithm"], "trees": len(trees), "features": row["feature_names"],
                   "target_pool": meta.get("target_pool"), "unit": meta.get("target_unit"),
                   "training_bbox": meta.get("training_bbox"), "reference_year": meta.get("reference_year"),
                   "historically_reported_metrics": meta.get("validation_metrics"),
                   "status": "unsigned_not_release_ready", "blocking": ["independent holdout for this fitted artifact",
                       "reconstructed and approved preprocessing contract", "release owner signature", "independent review"],
                   "parity_status": "not_recomputed_against_original_estimator_or_live_GEE"}
        dump(folder / "model_card.json", summary)
        bundles.append(summary)
    dump(output / "candidates.json", bundles)
    print(json.dumps({"registry_models": len(records), "historical_files": len(files), "metric_rows": len(metrics),
                      "agb_candidate_bundles": len(bundles), "output": str(output)}))


if __name__ == "__main__":
    main()
