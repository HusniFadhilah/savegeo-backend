"""Write a content-addressed, immutable calculation snapshot with its audit event."""
from __future__ import annotations

import hashlib
import json
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models.dmrv_job import DmrvSnapshot
from app.services.dmrv.audit import record_audit
from app.services.dmrv.authz import Principal
from app.services.dmrv.errors import DmrvError


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def freeze(db: Session, *, project_id: str, principal: Principal, kind: str, inputs: dict, outputs: dict,
           action: str, audit_after: dict, request_id: str | None) -> tuple[DmrvSnapshot, bool]:
    """Return ``(snapshot, created)``; identical content returns the existing row."""
    snapshot_hash = digest({"kind": kind, "inputs": inputs, "outputs": outputs})

    def _existing():
        return db.execute(select(DmrvSnapshot).where(
            DmrvSnapshot.project_id == project_id, DmrvSnapshot.snapshot_hash == snapshot_hash)).scalar_one_or_none()

    found = _existing()
    if found is not None:
        return found, False
    snapshot = DmrvSnapshot(id=str(uuid.uuid4()), project_id=project_id, job_id=None, kind=kind, inputs=inputs,
                            outputs=outputs, snapshot_hash=snapshot_hash, created_by=principal.key)
    try:
        db.add(snapshot)
        db.flush()
        record_audit(db, principal=principal, action=action, resource_type="snapshot", resource_id=snapshot.id,
                     project_id=project_id, after={"kind": kind, **audit_after}, snapshot_hash=snapshot_hash,
                     request_id=request_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        found = _existing()
        if found is None:
            raise
        return found, False
    except Exception:
        db.rollback()
        raise
    db.refresh(snapshot)
    return snapshot, True


def get_of_kind(db: Session, project_id: str, snapshot_id: str, kind: str) -> DmrvSnapshot:
    row = db.execute(select(DmrvSnapshot).where(
        DmrvSnapshot.id == snapshot_id, DmrvSnapshot.project_id == project_id)).scalar_one_or_none()
    if row is None or row.kind != kind:
        raise DmrvError(404, "not_found", f"Snapshot {kind} tidak ditemukan pada proyek ini.")
    return row
