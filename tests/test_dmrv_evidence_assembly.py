"""T-1: the producer of ``evidence_components``. Honest, fail-closed, content-addressed."""
import hashlib
import io
import json
import uuid
import zipfile

import pytest
from sqlalchemy import func, select

from app.db.models.dmrv_field import ImportBatch
from app.db.models.dmrv_integrity import DmrvIntegrityRecord, DmrvIntegrityRevision
from app.db.models.dmrv_job import DmrvSnapshot
from app.services.dmrv.evidence import REQUIRED_COMPONENTS
from tests.test_dmrv_integrity import ienv, save, setup_project  # noqa: F401 - pytest fixture
from tests.test_dmrv_projects import call, create, env as dmrv_env  # noqa: F401 - pytest fixture


def _assemble(client, project_id, viewer="admin:1"):
    return call(client, "POST", f"/dmrv/projects/{project_id}/evidence-assemblies", viewer=viewer)


def _snapshot_count(factory) -> int:
    with factory() as db:
        return db.execute(select(func.count()).select_from(DmrvSnapshot)).scalar_one()


def _accepted_record(factory, project_id, category, key, payload=None):
    """Insert an already-reviewed record and its retained revision, as ``review_record`` would leave them."""
    payload = payload or {"summary": f"{category}/{key}", "evidence": ["https://example.org/doc.pdf"]}
    record_id = str(uuid.uuid4())
    with factory() as db:
        db.add(DmrvIntegrityRecord(
            id=record_id, project_id=project_id, category=category, record_key=key, title=f"{category}/{key}",
            payload=payload, result={}, status="accepted", revision=2, created_by="admin:1", updated_by="admin:1",
            reviewed_by="admin:2", review_reason="reviewed",
        ))
        db.add(DmrvIntegrityRevision(
            id=str(uuid.uuid4()), record_id=record_id, revision=2, snapshot={"id": record_id},
            sha256=hashlib.sha256(record_id.encode()).hexdigest(),
        ))
        db.commit()
    return record_id


def _seed_everything(client, factory, project_id):
    """Create every artifact the eight rules need, each through the same tables the real flows use."""
    for category, key in [
        ("readiness", "methodology"), ("readiness", "baseline"), ("readiness", "field_protocol"),
        ("readiness", "leakage_permanence"), ("readiness", "data_licences"),
        ("satellite_provenance", "current"), ("accounting", "current"), ("uncertainty", "current"),
        ("validation", "current"),
    ]:
        _accepted_record(factory, project_id, category, key)
    period = call(
        client, "POST", f"/dmrv/projects/{project_id}/monitoring-periods", key="p-1",
        json={"name": "2026", "start_date": "2026-01-01", "end_date": "2026-12-31", "boundary_version": 1},
    )
    assert period.status_code == 201, period.text
    with factory() as db:
        db.add(ImportBatch(
            id=str(uuid.uuid4()), project_id=project_id, filename="plots.csv", sha256="a" * 64, size_bytes=10,
            mode="atomic", status="committed", summary={"rows": 3}, created_by="admin:1",
        ))
        db.add(DmrvSnapshot(
            id=str(uuid.uuid4()), project_id=project_id, job_id=None, kind="carbon", inputs={"x": 1},
            outputs={"carbon_mrv": {"estimate": {"status": "model_estimate"}, "validation": {"status": "failed"}}},
            snapshot_hash="b" * 64, created_by="admin:1",
        ))
        db.commit()


@pytest.fixture
def project(ienv):  # noqa: F811
    client, factory = ienv
    project_id, _ = setup_project(client)
    return client, factory, project_id


def test_empty_project_provides_nothing_and_says_why(project):
    client, factory, project_id = project
    response = _assemble(client, project_id)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["provided"] == 0 and body["required"] == 8
    assert [c["name"] for c in body["components"]] == list(REQUIRED_COMPONENTS)
    assert all(c["status"] == "missing" and c["reasons"] for c in body["components"])
    reasons = {c["name"]: c["reasons"] for c in body["components"]}
    assert "record_missing:readiness/baseline" in reasons["baseline_or_documented_not_applicable_decision"]
    assert "boundary_missing" not in reasons["spatial_artifacts_and_quality_report"]  # boundary exists in this fixture
    assert "record_missing:validation" in reasons["spatial_artifacts_and_quality_report"]


def test_assembly_is_content_addressed_and_preview_writes_nothing(project):
    client, factory, project_id = project
    before = _snapshot_count(factory)
    preview = call(client, "GET", f"/dmrv/projects/{project_id}/evidence-assemblies/preview")
    assert preview.status_code == 200 and preview.json()["provided"] == 0
    assert _snapshot_count(factory) == before

    first = _assemble(client, project_id)
    second = _assemble(client, project_id)
    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json()["snapshot_id"] == first.json()["snapshot_id"]
    assert second.json()["reused"] is True
    assert _snapshot_count(factory) == before + 1


def test_unreviewed_record_does_not_count_but_independently_accepted_one_does(project):
    client, factory, project_id = project
    base = f"/dmrv/projects/{project_id}/integrity"
    submitted = save(client, base, category="readiness", key="baseline")
    assert submitted.status_code == 200, submitted.text
    first = _assemble(client, project_id).json()
    baseline = next(c for c in first["components"] if c["name"] == "baseline_or_documented_not_applicable_decision")
    assert baseline["status"] == "missing"
    assert "record_not_accepted:readiness/baseline:submitted" in baseline["reasons"]

    accepted = call(
        client, "POST", f"{base}/records/{submitted.json()['id']}/review", viewer="admin:2", if_match='"1"',
        json={"decision": "accepted", "reason": "baseline evidence reviewed"},
    )
    assert accepted.status_code == 200, accepted.text
    second = _assemble(client, project_id).json()
    baseline = next(c for c in second["components"] if c["name"] == "baseline_or_documented_not_applicable_decision")
    assert baseline["status"] == "provided"
    assert second["snapshot_id"] != first["snapshot_id"]  # new state, new immutable snapshot; the old one is untouched
    assert second["provided"] == 1
    with factory() as db:
        old = db.get(DmrvSnapshot, first["snapshot_id"])
        assert old.outputs["evidence_components"]["baseline_or_documented_not_applicable_decision"]["status"] == "missing"


def test_only_one_of_two_leakage_routes_is_needed_but_uncertainty_always_is(project):
    client, factory, project_id = project
    _accepted_record(factory, project_id, "readiness", "leakage_permanence")
    body = _assemble(client, project_id).json()
    entry = next(c for c in body["components"] if c["name"] == "uncertainty_and_leakage_assessment")
    assert entry["status"] == "missing" and entry["reasons"] == ["record_missing:uncertainty"]
    _accepted_record(factory, project_id, "uncertainty", "current")
    body = _assemble(client, project_id).json()
    assert next(c for c in body["components"] if c["name"] == "uncertainty_and_leakage_assessment")["status"] == "provided"


def test_rejected_field_import_is_not_custody_evidence(project):
    client, factory, project_id = project
    _accepted_record(factory, project_id, "readiness", "field_protocol")
    with factory() as db:
        db.add(ImportBatch(
            id=str(uuid.uuid4()), project_id=project_id, filename="bad.csv", sha256="c" * 64, size_bytes=1,
            mode="atomic", status="rejected", summary={}, created_by="admin:1",
        ))
        db.commit()
    entry = next(c for c in _assemble(client, project_id).json()["components"]
                 if c["name"] == "field_qa_qc_and_data_chain_of_custody")
    assert entry["status"] == "missing" and entry["reasons"] == ["field_import_missing"]


def test_authorization_follows_project_membership_and_role(project):
    client, factory, project_id = project
    other = create(client, viewer="admin:2", key="other-project").json()["id"]
    assert _assemble(client, project_id, viewer="user:1").status_code == 404  # not a member: existence not leaked
    assert call(client, "GET", f"/dmrv/projects/{project_id}/evidence-assemblies/preview", viewer="user:1").status_code == 404
    # reviewers may read the preview but may not assemble
    assert call(client, "GET", f"/dmrv/projects/{project_id}/evidence-assemblies/preview", viewer="admin:2").status_code == 200
    assert _assemble(client, project_id, viewer="admin:2").status_code == 403
    assert other != project_id


def test_complete_chain_gives_a_ready_package_and_a_submittable_draft(project, monkeypatch, tmp_path):
    """The whole T-1 path: records -> assembly -> package -> draft -> submit (no hand-written snapshot)."""
    client, factory, project_id = project
    monkeypatch.setenv("DMRV_EVIDENCE_DIR", str(tmp_path))
    _seed_everything(client, factory, project_id)

    assembled = _assemble(client, project_id)
    assert assembled.status_code == 201, assembled.text
    body = assembled.json()
    assert body["provided"] == 8 and body["missing"] == []
    assert "not a statement that the evidence satisfies a methodology" in body["qualification"]

    package = call(
        client, "POST", f"/dmrv/projects/{project_id}/evidence-packages", key="asm-pkg",
        json={"snapshot_id": body["snapshot_id"]},
    )
    assert package.status_code == 201, package.text
    assert package.json()["readiness"] == "ready" and package.json()["missing_components"] == []
    manifest_paths = {e["path"] for e in package.json()["manifest"]["entries"]}
    assert {f"components/{name}.json" for name in REQUIRED_COMPONENTS} <= manifest_paths

    download = call(client, "GET", f"/dmrv/projects/{project_id}/evidence-packages/{package.json()['id']}/download")
    assert download.status_code == 200
    with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
        spatial = json.loads(archive.read("components/spatial_artifacts_and_quality_report.json"))
    assert spatial["boundary"]["checksum"] and spatial["quality_report"][0]["category"] == "validation"
    assert call(client, "GET", f"/dmrv/projects/{project_id}/evidence-packages/{package.json()['id']}/verify").json()["valid"]

    draft = call(
        client, "POST", f"/dmrv/projects/{project_id}/submissions", key="asm-sub",
        json={"evidence_package_id": package.json()["id"]},
    )
    assert draft.status_code == 201, draft.text
    submitted = call(client, "POST", f"/dmrv/projects/{project_id}/submissions/{draft.json()['id']}/submit")
    assert submitted.status_code == 200, submitted.text  # was always 409 evidence_incomplete before T-1
    assert submitted.json()["status"] == "submitted"


def test_one_missing_component_still_blocks_submission(project, monkeypatch, tmp_path):
    client, factory, project_id = project
    monkeypatch.setenv("DMRV_EVIDENCE_DIR", str(tmp_path))
    _seed_everything(client, factory, project_id)
    with factory() as db:
        row = db.execute(select(DmrvIntegrityRecord).where(
            DmrvIntegrityRecord.project_id == project_id, DmrvIntegrityRecord.record_key == "baseline")).scalar_one()
        row.status = "submitted"
        db.commit()
    body = _assemble(client, project_id).json()
    assert body["missing"] == ["baseline_or_documented_not_applicable_decision"]
    package = call(
        client, "POST", f"/dmrv/projects/{project_id}/evidence-packages", key="asm-pkg-2",
        json={"snapshot_id": body["snapshot_id"]},
    ).json()
    assert package["readiness"] == "incomplete"
    draft = call(client, "POST", f"/dmrv/projects/{project_id}/submissions", key="asm-sub-2",
                 json={"evidence_package_id": package["id"]}).json()
    refused = call(client, "POST", f"/dmrv/projects/{project_id}/submissions/{draft['id']}/submit")
    assert refused.status_code == 409 and refused.json()["code"] == "evidence_incomplete"
