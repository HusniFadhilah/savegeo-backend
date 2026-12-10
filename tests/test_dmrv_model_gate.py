"""Project-level model gate: a model's predictions against the project's own field plots (T-8)."""
import math

import pytest

from app.services.dmrv import analysis_handler, model_gate
from app.services.dmrv.estimator import t_quantile
from tests.test_dmrv_estimate import _body, _project, _seed_plots, dmrv_env  # noqa: F401 - pytest fixture
from tests.test_dmrv_projects import call

THRESHOLDS = {"max_abs_relative_bias": 0.1, "max_relative_rmse": 0.3, "min_plots": 5,
              "source": "Ambang contoh untuk uji, bukan ketetapan metodologi."}
MODEL = {"name": "demo-model", "version": "1.0", "artifact_sha256": "a" * 64}
# field densities from _seed_plots (Mg C/ha, carbon fraction 0.5)
OBSERVED = {"A1": 20.0, "A2": 25.0, "A3": 30.0, "B1": 40.0, "B2": 44.0}


def test_statistics_match_a_hand_calculation():
    pairs = [(20.0, 22.0), (25.0, 24.0), (30.0, 33.0), (40.0, 40.0)]
    result = model_gate.evaluate_pairs(pairs, THRESHOLDS | {"min_plots": 4})
    residuals = [2.0, -1.0, 3.0, 0.0]
    assert result["bias_mg_c_per_ha"] == pytest.approx(1.0)
    assert result["relative_bias"] == pytest.approx(1.0 / 28.75)
    assert result["rmse_mg_c_per_ha"] == pytest.approx(math.sqrt(14 / 4))
    sd = math.sqrt(sum((r - 1.0) ** 2 for r in residuals) / 3)
    assert result["bias_interval_90"]["half_width"] == pytest.approx(t_quantile(0.95, 3) * sd / 2)
    sst = sum((o - 28.75) ** 2 for o, _ in pairs)
    assert result["r2"] == pytest.approx(1 - 14 / sst)
    assert result["status"] == "passed" and result["failures"] == []


def test_each_threshold_can_fail_the_gate():
    pairs = [(20.0, 40.0), (25.0, 45.0), (30.0, 50.0), (40.0, 60.0), (44.0, 64.0)]
    result = model_gate.evaluate_pairs(pairs, THRESHOLDS)
    assert result["status"] == "failed"
    assert result["failures"] == ["relative_bias_above_limit", "relative_rmse_above_limit", "r2_not_above_zero"]


def test_too_few_plots_blocks_instead_of_passing():
    result = model_gate.evaluate_pairs([(20.0, 20.0), (25.0, 25.0), (30.0, 30.0)], THRESHOLDS)
    assert result == {"status": "blocked", "blockers": ["plots_below_minimum:3<5"]}


def _estimate(client, factory):
    project_id, period_id, area = _project(client, factory)
    _seed_plots(factory, project_id)
    body = call(client, "POST", f"/dmrv/projects/{project_id}/estimates/stratified", json=_body(period_id, area)).json()
    return project_id, body["snapshot_id"]


def _request(snapshot_id, predictions, **over):
    return {"model": MODEL, "estimate_snapshot_id": snapshot_id, "validation_design": "independent_site",
            "design_note": "Plot uji tidak dipakai melatih model contoh ini.", "thresholds": THRESHOLDS,
            "predictions": [{"plot_code": c, "predicted_mg_c_per_ha": v} for c, v in predictions.items()], **over}


def test_gate_takes_observed_values_from_the_frozen_estimate(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, snapshot_id = _estimate(client, factory)
    url = f"/dmrv/projects/{project_id}/model-gates"
    response = call(client, "POST", url, json=_request(snapshot_id, {c: v + 1 for c, v in OBSERVED.items()}))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["kind"] == "model_gate" and body["result"]["status"] == "passed"
    assert body["result"]["bias_mg_c_per_ha"] == pytest.approx(1.0)
    assert {p["plot_code"]: p["observed_mg_c_per_ha"] for p in body["inputs"]["pairs"]} == pytest.approx(OBSERVED)


def test_leaving_a_plot_out_or_adding_an_unknown_one_blocks(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, snapshot_id = _estimate(client, factory)
    predictions = {c: v for c, v in OBSERVED.items() if c != "B2"} | {"Z9": 10.0}
    body = call(client, "POST", f"/dmrv/projects/{project_id}/model-gates",
                json=_request(snapshot_id, predictions)).json()
    assert body["result"] == {"status": "blocked",
                              "blockers": ["prediction_for_unknown_plot:Z9", "prediction_missing:B2"]}


def test_duplicate_predictions_are_rejected(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, snapshot_id = _estimate(client, factory)
    request = _request(snapshot_id, OBSERVED)
    request["predictions"].append({"plot_code": "A1", "predicted_mg_c_per_ha": 1.0})
    assert call(client, "POST", f"/dmrv/projects/{project_id}/model-gates", json=request).status_code == 422


def _mrv(db, project_id):
    context = {"project_id": project_id, "carbon_provenance": {"model_pin": MODEL | {"id": 7}}}
    gate = model_gate.summary_for(db, project_id, MODEL | {"id": 7})
    return analysis_handler._carbon_mrv_status(context, {}, gate)["validation"]


def test_analysis_status_is_experimental_without_a_gate_and_follows_the_latest_one(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, snapshot_id = _estimate(client, factory)
    url = f"/dmrv/projects/{project_id}/model-gates"
    with factory() as db:
        before = _mrv(db, project_id)
    assert (before["status"], before["validation_type"], before["usage"]) == ("not_validated", "none", "experimental")

    call(client, "POST", url, json=_request(snapshot_id, {c: v * 2 for c, v in OBSERVED.items()}))
    with factory() as db:
        failed = _mrv(db, project_id)
    assert (failed["status"], failed["usage"], failed["gate_runs"], failed["gate_failures"]) == (
        "project_gate_failed", "experimental", 1, 1)

    passed_run = call(client, "POST", url, json=_request(snapshot_id, OBSERVED)).json()
    with factory() as db:
        passed = _mrv(db, project_id)
        other = model_gate.summary_for(db, project_id, MODEL | {"artifact_sha256": "b" * 64})
    assert (passed["status"], passed["usage"], passed["gate_runs"], passed["gate_failures"]) == (
        "project_gate_passed", "screening", 2, 1)  # an earlier failure stays visible
    assert passed["validation_type"] == "independent_site"
    assert passed["gate_snapshot_hash"] == passed_run["snapshot_hash"]
    assert other is None  # a gate belongs to one exact artifact


def test_monitoring_report_shows_the_gate_outcome_including_a_failure(dmrv_env, monkeypatch):  # noqa: F811
    from app.services.dmrv import evidence_assembly

    # the evidence section needs the integrity tables, which this fixture does not create
    monkeypatch.setattr(evidence_assembly, "preview", lambda *a, **k: {"components": []})
    client, factory = dmrv_env
    project_id, snapshot_id = _estimate(client, factory)
    url = f"/dmrv/projects/{project_id}/model-gates"
    call(client, "POST", url, json=_request(snapshot_id, {c: v * 2 for c, v in OBSERVED.items()}))
    report = call(client, "GET", f"/dmrv/projects/{project_id}/monitoring-report").text
    assert "Gerbang model" in report and "| Keputusan gerbang | failed |" in report
    assert "relative_bias_above_limit" in report
