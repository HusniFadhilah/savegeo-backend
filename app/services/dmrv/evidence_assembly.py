"""Evidence assembly: the producer of ``snapshot.outputs["evidence_components"]``.

``evidence.py`` only *consumes* that key and a submission is refused until all
eight components are ``provided``. This module is the missing producer. It
reads records that already exist in the system (independently reviewed
integrity records, boundary versions, monitoring periods, committed field
imports, analysis snapshots) and writes one immutable ``evidence_assembly``
snapshot.

Rules that keep it honest:

* A component is ``provided`` only when every artifact it needs exists *and* the
  reviewable ones carry the status ``accepted``. Accepted means a different
  member than the author decided it (enforced in ``integrity.review_record``).
* Nothing is generated, defaulted or inferred. An absent artifact leaves the
  component ``missing`` with machine-readable reasons; a missing artifact is
  never a zero and never a "not applicable" decision.
* ``provided`` records that evidence is attached and reviewed. It does not say
  the evidence meets a methodology, and it does not verify anything.
* The snapshot is content-addressed (no timestamps in the hashed document), so
  assembling the same state twice returns the same snapshot.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models.dmrv_boundary import BoundaryVersion
from app.db.models.dmrv_field import ImportBatch
from app.db.models.dmrv_integrity import DmrvIntegrityRecord, DmrvIntegrityRevision
from app.db.models.dmrv_job import DmrvSnapshot
from app.db.models.dmrv_monitoring import DmrvMonitoringPeriod
from app.db.models.dmrv_project import DmrvProject
from app.services.dmrv.audit import record_audit
from app.services.dmrv.authz import Principal, authorize
from app.services.dmrv.errors import DmrvError
from app.services.dmrv.evidence import REQUIRED_COMPONENTS
from app.services.dmrv.methodology import methodology_profile

KIND = "evidence_assembly"
ALGORITHM = "evidence_assembly_v1"
QUALIFICATION = (
    "provided = evidence is attached and was reviewed by a member other than its author. "
    "It is not a statement that the evidence satisfies a methodology, and it is not verification."
)

Reasons = list[str]
Built = tuple[Any, Reasons]  # (artifact or None, reasons)


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    ).hexdigest()


class _State:
    """Everything the rules read, loaded once so a rule never queries on its own."""

    def __init__(self, db: Session, project: DmrvProject) -> None:
        self.db = db
        self.project = project
        rows = db.execute(
            select(DmrvIntegrityRecord).where(DmrvIntegrityRecord.project_id == project.id)
            .order_by(DmrvIntegrityRecord.category, DmrvIntegrityRecord.record_key)
        ).scalars().all()
        self.records: dict[tuple[str, str], DmrvIntegrityRecord] = {(r.category, r.record_key): r for r in rows}
        self.by_category: dict[str, list[DmrvIntegrityRecord]] = {}
        for row in rows:
            self.by_category.setdefault(row.category, []).append(row)
        self.boundary = db.execute(
            select(BoundaryVersion).where(BoundaryVersion.project_id == project.id).order_by(BoundaryVersion.version.desc()).limit(1)
        ).scalar_one_or_none()
        self.periods = db.execute(
            select(DmrvMonitoringPeriod).where(DmrvMonitoringPeriod.project_id == project.id)
            .order_by(DmrvMonitoringPeriod.start_date, DmrvMonitoringPeriod.id)
        ).scalars().all()
        self.batches = db.execute(
            select(ImportBatch).where(ImportBatch.project_id == project.id, ImportBatch.status.in_(("committed", "partial")))
            .order_by(ImportBatch.created_at, ImportBatch.id)
        ).scalars().all()
        snapshots = db.execute(
            select(DmrvSnapshot).where(DmrvSnapshot.project_id == project.id, DmrvSnapshot.kind.in_(("carbon", "field_summary")))
            .order_by(DmrvSnapshot.created_at, DmrvSnapshot.id)
        ).scalars().all()
        self.carbon_snapshots = [s for s in snapshots if s.kind == "carbon" and isinstance((s.outputs or {}).get("carbon_mrv"), dict)]
        self.field_summaries = [s for s in snapshots if s.kind == "field_summary"]
        self.used: list[dict] = []  # (record id, revision, sha) actually cited, for the snapshot inputs

    def accepted(self, category: str, key: str | None = None) -> tuple[list[dict], Reasons]:
        """Accepted records of a category (or one keyed record) as citable artifacts."""
        label = f"{category}/{key}" if key else category
        rows = [self.records[(category, key)]] if key and (category, key) in self.records else ([] if key else list(self.by_category.get(category, [])))
        if not rows:
            return [], [f"record_missing:{label}"]
        artifacts: list[dict] = []
        reasons: Reasons = []
        for row in rows:
            if row.status != "accepted":
                reasons.append(f"record_not_accepted:{row.category}/{row.record_key}:{row.status}")
                continue
            revision = self.db.execute(
                select(DmrvIntegrityRevision).where(
                    DmrvIntegrityRevision.record_id == row.id, DmrvIntegrityRevision.revision == row.revision
                )
            ).scalar_one_or_none()
            if revision is None:
                reasons.append(f"revision_missing:{row.category}/{row.record_key}:{row.revision}")
                continue
            artifact = {
                "record_id": row.id, "category": row.category, "record_key": row.record_key, "title": row.title,
                "status": row.status, "revision": row.revision, "revision_sha256": revision.sha256,
                "reviewed_by": row.reviewed_by, "review_reason": row.review_reason,
                "payload": row.payload, "result": row.result,
            }
            artifacts.append(artifact)
            self.used.append({"record_id": row.id, "revision": row.revision, "revision_sha256": revision.sha256})
        if not artifacts and not reasons:
            reasons.append(f"record_missing:{label}")
        return artifacts, reasons


def _require(state: _State, *pairs: tuple[str, str | None]) -> Built:
    """All listed record groups must contribute at least one accepted record."""
    artifacts: list[dict] = []
    reasons: Reasons = []
    for category, key in pairs:
        found, why = state.accepted(category, key)
        if not found:
            reasons.extend(why)
        artifacts.extend(found)
    return (artifacts if not reasons else None), reasons


def _methodology(state: _State) -> Built:
    project = state.project
    reasons: Reasons = []
    profile = methodology_profile(project.methodology_id, project.methodology_version)
    if not project.methodology_id or not project.methodology_version:
        reasons.append("project_methodology_not_set")
    elif profile is None:
        reasons.append(f"methodology_pack_unsupported:{project.methodology_id}@{project.methodology_version}")
    records, why = _require(state, ("readiness", "methodology"))
    reasons.extend(why)
    if reasons:
        return None, reasons
    assert profile is not None
    return {
        "methodology": {"id": project.methodology_id, "version": project.methodology_version, "pack_id": profile["pack_id"]},
        "official_sources": [{k: s.get(k) for k in ("id", "title", "url") if k in s} for s in profile["sources"]],
        "records": records,
    }, []


def _monitoring(state: _State) -> Built:
    reasons: Reasons = []
    if not state.periods:
        reasons.append("monitoring_period_missing")
    if not state.carbon_snapshots:
        reasons.append("analysis_snapshot_missing:carbon")
    records, why = _require(state, ("satellite_provenance", None))
    reasons.extend(why)
    if reasons:
        return None, reasons
    return {
        "monitoring_periods": [
            {"id": p.id, "name": p.name, "start_date": p.start_date.isoformat(), "end_date": p.end_date.isoformat(),
             "status": p.status, "boundary_version_id": p.boundary_version_id, "revision": p.revision}
            for p in state.periods
        ],
        "analysis_snapshots": [
            {"snapshot_id": s.id, "snapshot_hash": s.snapshot_hash, "kind": s.kind,
             "carbon_mrv_status": {
                 name: ((s.outputs["carbon_mrv"].get(name) or {}).get("status"))
                 for name in ("estimate", "calibration", "validation", "segmentation", "review", "accounting", "registry")
             }}
            for s in state.carbon_snapshots
        ],
        "satellite_provenance": records,
    }, []


def _baseline(state: _State) -> Built:
    records, reasons = _require(state, ("readiness", "baseline"))
    return ({"records": records} if records else None), reasons


def _accounting(state: _State) -> Built:
    records, reasons = _require(state, ("accounting", None))
    return ({"records": records} if records else None), reasons


def _uncertainty(state: _State) -> Built:
    reasons: Reasons = []
    uncertainty, why = _require(state, ("uncertainty", None))
    reasons.extend(why)
    # Leakage: the VMD0054 calculation, or the reviewed readiness criterion, is enough; neither is not.
    leakage, why_calc = _require(state, ("vmd0054_leakage", None))
    if not leakage:
        leakage, why_crit = _require(state, ("readiness", "leakage_permanence"))
        if not leakage:
            reasons.extend(why_calc + why_crit)
    if reasons:
        return None, reasons
    return {"uncertainty": uncertainty, "leakage": leakage}, []


def _field_qa(state: _State) -> Built:
    reasons: Reasons = []
    if not state.batches:
        reasons.append("field_import_missing")
    protocol, why = _require(state, ("readiness", "field_protocol"))
    reasons.extend(why)
    if reasons:
        return None, reasons
    return {
        "field_protocol": protocol,
        "import_batches": [
            {"id": b.id, "filename": b.filename, "sha256": b.sha256, "size_bytes": b.size_bytes, "mode": b.mode,
             "status": b.status, "summary": b.summary}
            for b in state.batches
        ],
        "field_summary_snapshots": [{"snapshot_id": s.id, "snapshot_hash": s.snapshot_hash} for s in state.field_summaries],
    }, []


def _spatial(state: _State) -> Built:
    reasons: Reasons = []
    if state.boundary is None:
        reasons.append("boundary_missing")
    quality, why = _require(state, ("validation", None))
    reasons.extend(why)
    if reasons:
        return None, reasons
    assert state.boundary is not None
    b = state.boundary
    return {
        "boundary": {"id": b.id, "version": b.version, "crs": b.crs, "area_ha": b.area_ha,
                     "area_method": b.area_method, "checksum": b.checksum, "reason": b.reason},
        "quality_report": quality,
    }, []


def _report_and_licences(state: _State) -> Built:
    records, reasons = _require(state, ("readiness", "data_licences"))
    return ({"records": records} if records else None), reasons


_RULES = {
    "methodology_mapping_and_approval": _methodology,
    "monitoring_run_scene_and_model_provenance": _monitoring,
    "baseline_or_documented_not_applicable_decision": _baseline,
    "accounting_ledger_and_input_snapshot": _accounting,
    "uncertainty_and_leakage_assessment": _uncertainty,
    "field_qa_qc_and_data_chain_of_custody": _field_qa,
    "spatial_artifacts_and_quality_report": _spatial,
    "reproducible_report_and_distribution_licences": _report_and_licences,
}
assert set(_RULES) == set(REQUIRED_COMPONENTS), "every required evidence component needs an assembly rule"


def evaluate(db: Session, project_id: str) -> tuple[dict, dict]:
    """Return ``(inputs, outputs)`` of the assembly snapshot for the project's current state. Writes nothing."""
    project = db.get(DmrvProject, project_id)
    if project is None:
        raise DmrvError(404, "not_found", "Proyek tidak ditemukan.")
    state = _State(db, project)
    components: dict[str, dict] = {}
    for name in REQUIRED_COMPONENTS:
        artifact, reasons = _RULES[name](state)
        components[name] = (
            {"status": "provided", "artifact": artifact}
            if artifact is not None and not reasons
            else {"status": "missing", "reasons": sorted(set(reasons)) or ["unspecified"]}
        )
    cited = sorted({(u["record_id"], u["revision"], u["revision_sha256"]) for u in state.used})
    inputs = {
        "algorithm": ALGORITHM,
        "project": {"id": project.id, "revision": project.revision,
                    "methodology": f"{project.methodology_id}@{project.methodology_version}"},
        "integrity_records": [{"record_id": r, "revision": v, "revision_sha256": h} for r, v, h in cited],
        "boundary": {"version": state.boundary.version, "checksum": state.boundary.checksum} if state.boundary else None,
        "monitoring_period_ids": [p.id for p in state.periods],
        "import_batch_ids": [b.id for b in state.batches],
        "analysis_snapshot_hashes": [s.snapshot_hash for s in state.carbon_snapshots],
    }
    missing = [name for name in REQUIRED_COMPONENTS if components[name]["status"] != "provided"]
    outputs = {
        "evidence_components": components,
        "assembly_summary": {
            "provided": len(REQUIRED_COMPONENTS) - len(missing),
            "required": len(REQUIRED_COMPONENTS),
            "missing": missing,
            "qualification": QUALIFICATION,
        },
    }
    return inputs, outputs


def summarize(outputs: dict) -> list[dict]:
    rows = []
    for name in REQUIRED_COMPONENTS:
        entry = outputs["evidence_components"][name]
        rows.append({"name": name, "status": entry["status"], "reasons": entry.get("reasons", [])})
    return rows


def preview(db: Session, *, project_id: str, principal: Principal) -> dict:
    authorize(db, project_id, principal, "evidence.read")
    _, outputs = evaluate(db, project_id)
    return {"components": summarize(outputs), **outputs["assembly_summary"]}


def assemble(db: Session, *, project_id: str, principal: Principal, request_id: str | None) -> tuple[DmrvSnapshot, bool]:
    """Write (or reuse) the immutable assembly snapshot for the project's current state."""
    authorize(db, project_id, principal, "evidence.write")
    inputs, outputs = evaluate(db, project_id)
    snapshot_hash = _digest({"kind": KIND, "algorithm": ALGORITHM, "inputs": inputs, "outputs": outputs})

    def _existing() -> DmrvSnapshot | None:
        return db.execute(
            select(DmrvSnapshot).where(DmrvSnapshot.project_id == project_id, DmrvSnapshot.snapshot_hash == snapshot_hash)
        ).scalar_one_or_none()

    found = _existing()
    if found is not None:
        return found, False
    snapshot = DmrvSnapshot(
        id=str(uuid.uuid4()), project_id=project_id, job_id=None, kind=KIND, inputs=inputs, outputs=outputs,
        snapshot_hash=snapshot_hash, created_by=principal.key,
    )
    try:
        db.add(snapshot)
        db.flush()
        record_audit(
            db, principal=principal, action="evidence.assembly.create", resource_type="snapshot",
            resource_id=snapshot.id, project_id=project_id,
            after={"kind": KIND, **outputs["assembly_summary"]}, snapshot_hash=snapshot_hash, request_id=request_id,
        )
        db.commit()
    except IntegrityError:
        db.rollback()  # a concurrent identical assembly won the unique (project, hash) race
        found = _existing()
        if found is None:
            raise
        return found, False
    except Exception:
        db.rollback()
        raise
    db.refresh(snapshot)
    return snapshot, True
