"""Coverage for modules that had no direct test (finding T-9): credit-event log, mobile field
capture, registry connector configuration and sample-plan deployment."""
import json
import uuid

import pytest
from sqlalchemy import func, select

from app.db.models.dmrv_advanced import DmrvCreditEvent, DmrvFieldCapture
from app.db.models.dmrv_field import SurveyPlot
from app.db.models.dmrv_integrity import DmrvIntegrityRecord
from app.services.dmrv import registry_connector
from app.services.dmrv.errors import DmrvError
from tests.test_dmrv_integrity import dmrv_env, ienv, setup_project  # noqa: F401 - pytest fixtures
from tests.test_dmrv_projects import call

OUTSIDER = "admin:2"


def _event(kind, quantity, *, owner_from=None, owner_to=None, date="2026-03-01", batch="B-1", registry="Verra",
           event_id=None, transaction=None):
    return {
        "event_id": event_id or str(uuid.uuid4()), "batch_reference": batch, "event_type": kind, "quantity": quantity,
        "owner_from": owner_from, "owner_to": owner_to, "registry": registry,
        "external_transaction_id": transaction or str(uuid.uuid4()), "effective_date": date,
        "evidence": ["https://example.org/registry-record"],
    }


def _project(client):
    return setup_project(client, reviewer=False)


# ---------------------------------------------------------------- credit events

def test_credit_events_keep_a_reported_balance_and_refuse_overspending(ienv):  # noqa: F811
    client, factory = ienv
    _, base = _project(client)
    url = f"{base}/credit-events"
    issuance = _event("issuance_reported", 100, owner_to="A", date="2026-01-01")
    assert call(client, "POST", url, json=issuance).status_code == 201
    assert call(client, "POST", url, json=issuance).status_code == 200  # same event again: no second row
    changed = call(client, "POST", url, json={**issuance, "quantity": 101})
    assert changed.status_code == 409 and "event_id_reused" in changed.text

    move = _event("transfer_reported", 40, owner_from="A", owner_to="B", date="2026-02-01")
    assert call(client, "POST", url, json=move).status_code == 201
    overspend = call(client, "POST", url, json=_event("retirement_reported", 41, owner_from="B"))
    assert overspend.status_code == 409 and "reported_balance_insufficient" in overspend.text
    early = call(client, "POST", url, json=_event("retirement_reported", 1, owner_from="B", date="2026-01-15"))
    assert early.status_code == 422 and "event_date_out_of_order" in early.text
    other = call(client, "POST", url, json=_event("retirement_reported", 1, owner_from="B", registry="Gold"))
    assert other.status_code == 422 and "registry_mismatch" in other.text
    second_issue = call(client, "POST", url, json=_event("issuance_reported", 5, owner_to="C"))
    assert second_issue.status_code == 409 and "issuance_already_reported" in second_issue.text
    orphan = call(client, "POST", url, json=_event("transfer_reported", 1, owner_from="A", owner_to="B", batch="B-2"))
    assert orphan.status_code == 422 and "issuance_required" in orphan.text

    log = call(client, "GET", url).json()
    assert len(log["events"]) == 2
    assert {(b["owner"], b["quantity"]) for b in log["batches"][0]["reported_balances"]} == {("A", 60), ("B", 40)}
    assert "not an official registry balance" in log["qualification"]
    assert {e["record_status"] for e in log["events"]} == {"reported_internal_only"}
    assert call(client, "GET", url, viewer=OUTSIDER).status_code == 404
    with factory() as db:
        assert db.execute(select(func.count()).select_from(DmrvCreditEvent)).scalar_one() == 2


def test_the_same_registry_transaction_cannot_be_reported_twice(ienv):  # noqa: F811
    client, _ = ienv
    _, base = _project(client)
    url = f"{base}/credit-events"
    first = _event("issuance_reported", 10, owner_to="A", transaction="TX-1")
    assert call(client, "POST", url, json=first).status_code == 201
    again = call(client, "POST", url, json=_event("issuance_reported", 10, owner_to="A", batch="B-9", transaction="TX-1"))
    assert again.status_code == 409 and "duplicate_registry_transaction" in again.text


# ---------------------------------------------------------------- mobile field capture

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _capture(**over):
    return {"capture_id": str(uuid.uuid4()), "plot_code": "P1", "observed_at": "2026-03-01T08:00:00+07:00",
            "latitude": -6.995, "longitude": 110.005, "gps_accuracy_m": 5, "observation": "Pohon diukur.", **over}


def _send(client, project_id, payload, photo=None, viewer="admin:1"):
    files = {"file": ("foto.png", photo, "image/png")} if photo is not None else None
    return call(client, "POST", f"/dmrv/projects/{project_id}/field-data/captures", viewer=viewer,
                data={"data": json.dumps(payload)}, **({"files": files} if files else {}))


def test_capture_flags_position_and_accuracy_problems_without_changing_the_plot(ienv):  # noqa: F811
    client, factory = ienv
    project_id, _ = _project(client)
    with factory() as db:
        db.add(SurveyPlot(id="plot-1", project_id=project_id, plot_code="P1", latitude=-6.995, longitude=110.005,
                          area_m2=400.0, area_basis="measured"))
        db.commit()
    clean = _send(client, project_id, _capture())
    assert clean.status_code == 201, clean.text
    assert clean.json()["qa_flags"] == []
    far = _send(client, project_id, _capture(latitude=-6.9, gps_accuracy_m=45)).json()
    assert set(far["qa_flags"]) == {"gps_offset_from_registered_plot_review", "gps_accuracy_over_30m_review",
                                    "coordinate_outside_current_boundary_review"}
    unknown = _send(client, project_id, _capture(plot_code="ZZ", gps_accuracy_m=None)).json()
    assert set(unknown["qa_flags"]) == {"plot_code_not_in_project_register", "gps_accuracy_not_recorded"}
    with factory() as db:
        assert db.get(SurveyPlot, "plot-1").latitude == pytest.approx(-6.995)


def test_capture_photo_is_checked_stored_and_readable_only_by_members(ienv):  # noqa: F811
    client, factory = ienv
    project_id, _ = _project(client)
    bad = _send(client, project_id, _capture(), photo=b"GIF89a not allowed")
    assert bad.status_code == 422 and "photo_format" in bad.text
    stored = _send(client, project_id, _capture(), photo=PNG)
    assert stored.status_code == 201, stored.text
    url = stored.json()["photo_url"]
    assert call(client, "GET", url).content == PNG
    assert call(client, "GET", url, viewer=OUTSIDER).status_code == 404
    assert _send(client, project_id, _capture(), viewer=OUTSIDER).status_code == 404
    with factory() as db:
        assert db.execute(select(func.count()).select_from(DmrvFieldCapture)).scalar_one() == 1


# ---------------------------------------------------------------- registry connector configuration

ENV = ("SAVEGEO_REGISTRY_PROVIDER", "SAVEGEO_REGISTRY_READONLY_ENDPOINT",
       "SAVEGEO_REGISTRY_READONLY_TOKEN", "SAVEGEO_REGISTRY_ALLOWED_HOSTS")


def _configure(monkeypatch, **over):
    values = {"SAVEGEO_REGISTRY_PROVIDER": "verra_gateway",
              "SAVEGEO_REGISTRY_READONLY_ENDPOINT": "https://registry.example.org/api",
              "SAVEGEO_REGISTRY_READONLY_TOKEN": "secret-token-value",
              "SAVEGEO_REGISTRY_ALLOWED_HOSTS": "registry.example.org", **over}
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_connector_is_closed_until_fully_configured_and_never_reports_the_token(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    assert registry_connector.status()["configured"] is False
    with pytest.raises(DmrvError) as err:
        registry_connector.fetch("Verra Registry", "p")
    assert err.value.code == "registry_connector_not_configured"
    _configure(monkeypatch)
    ready = registry_connector.status()
    assert ready["configured"] is True and ready["write_operations"] is False
    assert "secret-token-value" not in json.dumps(ready)


@pytest.mark.parametrize("override", [
    {"SAVEGEO_REGISTRY_READONLY_ENDPOINT": "http://registry.example.org/api"},
    {"SAVEGEO_REGISTRY_ALLOWED_HOSTS": "other.example.org"},
    {"SAVEGEO_REGISTRY_PROVIDER": "something_else"},
    {"SAVEGEO_REGISTRY_READONLY_TOKEN": ""},
])
def test_connector_rejects_unsafe_or_partial_configuration(monkeypatch, override):
    _configure(monkeypatch, **override)
    assert registry_connector.status()["configured"] is False


# ---------------------------------------------------------------- sample-plan deployment

def _plan(factory, project_id, *, status="accepted", points=((-6.995, 110.002), (-6.995, 110.006))):
    record_id = str(uuid.uuid4())
    with factory() as db:
        db.add(DmrvIntegrityRecord(
            id=record_id, project_id=project_id, category="sampling_plan", record_key="current", title="Rencana",
            payload={"plot_area_m2": 400}, result={
                "recommended_plot_count": len(points), "project_context": {"boundary_version": 1},
                "strata": [{"stratum": "A", "plot_locations": [{"lat": a, "lon": o} for a, o in points]}],
            }, status=status, revision=1, created_by="admin:1", updated_by="admin:1",
        ))
        db.commit()
    return record_id


def _plot_count(factory):
    with factory() as db:
        return db.execute(select(func.count()).select_from(SurveyPlot)).scalar_one()


def test_only_an_accepted_plan_creates_plots_and_deploying_twice_adds_nothing(ienv):  # noqa: F811
    client, factory = ienv
    project_id, base = _project(client)
    draft = _plan(factory, project_id, status="draft")
    refused = call(client, "POST", f"{base}/records/{draft}/deploy-plots")
    assert refused.status_code == 409 and "sampling_plan_review_required" in refused.text
    assert _plot_count(factory) == 0
    with factory() as db:
        db.get(DmrvIntegrityRecord, draft).status = "accepted"
        db.commit()
    first = call(client, "POST", f"{base}/records/{draft}/deploy-plots")
    assert first.status_code == 200, first.text
    assert len(first.json()["created_plot_codes"]) == 2
    assert call(client, "POST", f"{base}/records/{draft}/deploy-plots").status_code == 200
    assert _plot_count(factory) == 2


def test_a_plan_with_a_point_outside_the_boundary_creates_no_plot(ienv):  # noqa: F811
    client, factory = ienv
    project_id, base = _project(client)
    record = _plan(factory, project_id, points=((-6.995, 110.002), (-6.5, 110.006)))
    refused = call(client, "POST", f"{base}/records/{record}/deploy-plots")
    assert refused.status_code == 422 and "plot_outside_project_boundary" in refused.text
    assert _plot_count(factory) == 0


def test_resending_a_capture_after_a_lost_response_does_not_duplicate_it(ienv):  # noqa: F811
    client, factory = ienv
    project_id, _ = _project(client)
    payload = _capture()
    assert _send(client, project_id, payload, photo=PNG).status_code == 201
    again = _send(client, project_id, payload, photo=PNG)
    assert again.status_code == 200, again.text
    changed = _send(client, project_id, {**payload, "observation": "Isi lain."}, photo=PNG)
    assert changed.status_code == 409 and "capture_id_reused" in changed.text
    with factory() as db:
        assert db.execute(select(func.count()).select_from(DmrvFieldCapture)).scalar_one() == 1


# ---------------------------------------------------------------- registry reconciliation, imagery provenance, triage

def _save(client, base, category, key, payload):
    return call(client, "PUT", f"{base}/records/{category}/{key}", if_match="0",
                json={"title": f"{category} uji", "payload": payload, "status": "draft"})


def test_registry_import_is_compared_with_the_reported_log_and_changes_nothing(ienv):  # noqa: F811
    client, factory = ienv
    _, base = _project(client)
    issued = _event("issuance_reported", 100, owner_to="A", date="2026-01-01", transaction="TX-1")
    assert call(client, "POST", f"{base}/credit-events", json=issued).status_code == 201
    row = {"external_project_id": "VCS-1", "vintage": 2025, "serial": "B-1", "event_type": "issuance",
           "event_date": "2026-01-01", "quantity": 90, "account": "A", "transaction_id": "TX-1"}
    saved = _save(client, base, "registry_import", "q1",
                  {"registry": "Verra", "rows": [row, {**row, "transaction_id": "TX-2"}]})
    assert saved.status_code in (200, 201), saved.text
    result = saved.json()["result"]
    assert (result["matched_count"], result["mismatch_count"], result["external_only_count"]) == (1, 1, 1)
    matched = next(r for r in result["rows"] if r["match_status"] == "matched")
    assert matched["quantity_matches"] is False and matched["date_matches"] is True
    with factory() as db:
        assert db.execute(select(DmrvCreditEvent.quantity)).scalar_one() == 100


def test_imagery_provenance_must_point_at_a_snapshot_of_the_same_project(ienv):  # noqa: F811
    client, _ = ienv
    _, base = _project(client)
    snapshot_id = str(uuid.uuid4())
    payload = {"snapshot_id": snapshot_id, "data_source": "Sentinel-2", "observation_start": "2026-01-01",
               "observation_end": "2026-02-01", "aerosol_status": "unknown", "processing_version": "uji-1"}
    refused = _save(client, base, "satellite_provenance", snapshot_id, payload)
    assert refused.status_code == 422 and "snapshot_not_found" in refused.text
    wrong_key = _save(client, base, "satellite_provenance", "current", payload)
    assert wrong_key.status_code == 422 and "snapshot_key_mismatch" in wrong_key.text


def test_reviewer_triage_lists_missing_evidence_and_never_decides_credit_loss(ienv):  # noqa: F811
    client, _ = ienv
    _, base = _project(client)
    body = call(client, "GET", f"{base}/risk-priority").json()
    assert body["priority"] == "elevated" and body["open_risks"] == 0
    assert {f["key"] for f in body["factors"]} == {
        "satellite_provenance_missing", "spatial_validation_missing", "field_verification_missing",
        "accounting_record_missing"}
    assert "do not establish carbon loss" in body["qualification"]
    assert call(client, "GET", f"{base}/risk-priority", viewer=OUTSIDER).status_code == 404
