"""Stratified estimator, allometry registry, and the estimate endpoint."""
import datetime as dt
import math
import uuid

import pytest
from sqlalchemy import func, select

from app.db.models.dmrv_field import SurveyPlot, SurveyVisit, TreeMeasurement
from app.db.models.dmrv_job import DmrvSnapshot
from app.db.models.dmrv_monitoring import DmrvMonitoringPeriod
from app.services.dmrv.allometry import AllometricModel, AllometryError
from app.services.dmrv.estimator import StratumSample, stratified_estimate, t_quantile
from tests.test_dmrv_projects import SQUARE, call, create, env as dmrv_env  # noqa: F401 - pytest fixture


# ---------------------------------------------------------------- estimator (pure)

@pytest.mark.parametrize("p, df, expected", [
    (0.975, 1, 12.7062047), (0.975, 2, 4.3026527), (0.975, 10, 2.2281389), (0.95, 5, 2.0150484),
    (0.95, 30, 1.6972609), (0.90, 3, 1.6377444), (0.975, 120, 1.9799304),
])
def test_t_quantile_matches_published_tables(p, df, expected):
    assert t_quantile(p, df) == pytest.approx(expected, abs=2e-6)


def test_t_quantile_agrees_with_scipy_when_available():
    stats = pytest.importorskip("scipy.stats")
    for df in (1.3, 2.7, 6.1, 18.9, 250.0):
        for p in (0.9, 0.95, 0.975):
            assert t_quantile(p, df) == pytest.approx(stats.t.ppf(p, df), rel=1e-8)


def test_stratified_estimate_matches_hand_calculation():
    # A: 60 ha, plots 10,12,14 -> mean 12, s2 4 ; B: 40 ha, plots 20,22 -> mean 21, s2 2
    result = stratified_estimate([StratumSample("A", 60.0, (10.0, 12.0, 14.0)), StratumSample("B", 40.0, (20.0, 22.0))], 0.95)
    assert result["status"] == "estimated"
    assert result["mean_mg_c_per_ha"] == pytest.approx(0.6 * 12 + 0.4 * 21)  # 15.6
    var = 0.6 ** 2 * 4 / 3 + 0.4 ** 2 * 2 / 2  # 0.48 + 0.16
    assert result["se_mg_c_per_ha"] == pytest.approx(math.sqrt(var))
    df = var ** 2 / ((0.48 ** 2) / 2 + (0.16 ** 2) / 1)
    assert result["df"] == pytest.approx(df)
    half = t_quantile(0.975, df) * math.sqrt(var)
    assert result["interval_mg_c_per_ha"]["half_width"] == pytest.approx(half)
    assert result["stock_mg_c"] == pytest.approx(100 * 15.6)
    assert result["stock_interval_mg_c"]["lower"] == pytest.approx(100 * (15.6 - half))
    assert "bukan klaim kredit" in result["qualification"]


def test_a_single_plot_stratum_blocks_the_estimate_instead_of_inventing_variance():
    result = stratified_estimate([StratumSample("A", 10.0, (5.0, 6.0)), StratumSample("B", 10.0, (7.0,))], 0.9)
    assert result == {"status": "blocked", "blockers": ["stratum_plots_below_minimum:B:1<2"]}


def test_identical_plots_are_flagged_not_treated_as_perfect_precision():
    result = stratified_estimate([StratumSample("A", 10.0, (5.0, 5.0))], 0.9)
    assert result["status"] == "estimated" and result["warnings"] == ["zero_variance_all_strata"]
    assert result["df"] is None


@pytest.mark.parametrize("bad", [(-1.0, 2.0), (float("nan"), 2.0)])
def test_invalid_plot_values_block(bad):
    assert stratified_estimate([StratumSample("A", 10.0, bad)], 0.9)["status"] == "blocked"


# ---------------------------------------------------------------- allometry

POWER = dict(id="demo-power", form="power_dbh", params={"a": 0.1, "b": 2.0}, dbh_cm_min=5, dbh_cm_max=40,
             citation="Contoh uji, bukan persamaan nyata (sintetis)", scope="uji")


def test_allometry_applies_the_registered_equation_and_refuses_to_extrapolate():
    model = AllometricModel.create(**POWER)
    assert model.biomass_kg(10.0) == pytest.approx(0.1 * 100)
    for dbh, code in ((4.9, "dbh_out_of_range"), (40.1, "dbh_out_of_range"), (None, "dbh_missing")):
        with pytest.raises(AllometryError) as err:
            model.biomass_kg(dbh)
        assert err.value.code == code


def test_height_equation_needs_height_and_a_height_range():
    with pytest.raises(AllometryError):
        AllometricModel.create(**{**POWER, "form": "power_dbh2h"})  # no height range
    model = AllometricModel.create(**{**POWER, "form": "power_dbh2h", "params": {"a": 0.05, "b": 1.0},
                                      "height_m_min": 2, "height_m_max": 30})
    assert model.biomass_kg(10.0, 10.0) == pytest.approx(0.05 * 1000)
    with pytest.raises(AllometryError) as err:
        model.biomass_kg(10.0, None)
    assert err.value.code == "height_missing"
    with pytest.raises(AllometryError) as err:
        model.biomass_kg(10.0, 31.0)
    assert err.value.code == "height_out_of_range"


def test_quadratic_log_form_and_required_provenance():
    model = AllometricModel.create(**{**POWER, "form": "quadratic_log_dbh", "params": {"a": -1.0, "b": 2.0, "c": 0.01}})
    ln = math.log(20.0)
    assert model.biomass_kg(20.0) == pytest.approx(math.exp(-1.0 + 2.0 * ln + 0.01 * ln * ln))
    with pytest.raises(AllometryError) as err:
        AllometricModel.create(**{**POWER, "citation": "x"})
    assert err.value.code == "provenance_required"
    with pytest.raises(AllometryError):
        AllometricModel.create(**{**POWER, "params": {"a": 0.1}})


# ---------------------------------------------------------------- endpoint

def _project(client, factory, *, started=True):
    project_id = create(client).json()["id"]
    boundary = call(client, "POST", f"/dmrv/projects/{project_id}/boundaries", json={"geojson": SQUARE, "reason": "fixture"})
    assert boundary.status_code == 201, boundary.text
    period = call(client, "POST", f"/dmrv/projects/{project_id}/monitoring-periods", key="est-period",
                  json={"name": "2026", "start_date": "2026-01-01", "end_date": "2026-12-31", "boundary_version": 1})
    assert period.status_code == 201, period.text
    if started:
        with factory() as db:
            db.get(DmrvMonitoringPeriod, period.json()["id"]).status = "in_progress"
            db.commit()
    return project_id, period.json()["id"], boundary.json()["area_ha"]


def _plot(factory, project_id, code, biomass_kg, *, date="2026-06-01", area_m2=400.0, dbh=None, height=None):
    with factory() as db:
        plot = SurveyPlot(id=str(uuid.uuid4()), project_id=project_id, plot_code=code, area_m2=area_m2, area_basis="measured")
        visit = SurveyVisit(id=str(uuid.uuid4()), plot_id=plot.id, visit_date=dt.date.fromisoformat(date))
        db.add_all([plot, visit])
        db.flush()
        for i, kg in enumerate(biomass_kg):
            db.add(TreeMeasurement(visit_id=visit.id, tree_code=f"T{i}", biomass_kg=kg, status="live",
                                   dbh_cm=dbh[i] if dbh else None, height_m=height[i] if height else None))
        db.commit()


def _body(period_id, area_ha, **over):
    body = {
        "monitoring_period_id": period_id, "confidence_level": 0.9, "biomass_source": "reported", "carbon_fraction": 0.5,
        "strata": [
            {"key": "A", "area_ha": area_ha * 0.6, "plot_codes": ["A1", "A2", "A3"]},
            {"key": "B", "area_ha": area_ha * 0.4, "plot_codes": ["B1", "B2"]},
        ],
    }
    body.update(over)
    return body


def _seed_plots(factory, project_id):
    # 400 m2 plots: density (Mg C/ha) = sum(kg)/1000/0.04*0.5 = sum(kg)*0.0125
    for code, kg in {"A1": [800, 800], "A2": [1000, 1000], "A3": [1200, 1200], "B1": [1600, 1600], "B2": [1760, 1760]}.items():
        _plot(factory, project_id, code, kg)


def test_estimate_endpoint_reproduces_the_hand_calculation_and_is_content_addressed(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    _seed_plots(factory, project_id)
    url = f"/dmrv/projects/{project_id}/estimates/stratified"
    first = call(client, "POST", url, json=_body(period_id, area))
    assert first.status_code == 201, first.text
    result = first.json()["result"]
    # A densities 20, 25, 30 (mean 25); B densities 40, 44 (mean 42)
    assert result["status"] == "estimated" and result["n_plots"] == 5
    assert result["mean_mg_c_per_ha"] == pytest.approx(0.6 * 25 + 0.4 * 42)
    assert result["stock_mg_c"] == pytest.approx(area * (0.6 * 25 + 0.4 * 42))
    assert first.json()["inputs"]["carbon_fraction_is_placeholder"] is False
    again = call(client, "POST", url, json=_body(period_id, area))
    assert again.status_code == 200 and again.json()["snapshot_id"] == first.json()["snapshot_id"] and again.json()["reused"]
    different = call(client, "POST", url, json=_body(period_id, area, confidence_level=0.95))
    assert different.status_code == 201 and different.json()["snapshot_id"] != first.json()["snapshot_id"]
    with factory() as db:
        assert db.execute(select(func.count()).select_from(DmrvSnapshot).where(DmrvSnapshot.kind == "stratified_estimate")).scalar_one() == 2


def test_missing_carbon_fraction_uses_the_placeholder_and_says_so(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    _seed_plots(factory, project_id)
    body = _body(period_id, area)
    del body["carbon_fraction"]
    response = call(client, "POST", f"/dmrv/projects/{project_id}/estimates/stratified", json=body)
    assert response.status_code == 201
    assert response.json()["inputs"]["carbon_fraction"] == 0.47
    assert response.json()["inputs"]["carbon_fraction_is_placeholder"] is True


def test_unusable_plots_are_excluded_visibly_and_a_thin_stratum_blocks(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    _seed_plots(factory, project_id)
    with factory() as db:  # B2 has a tree without biomass: its density would be understated, so it is excluded
        visit = db.execute(select(SurveyVisit).join(SurveyPlot).where(SurveyPlot.plot_code == "B2")).scalar_one()
        db.add(TreeMeasurement(visit_id=visit.id, tree_code="T9", biomass_kg=None, status="live"))
        db.commit()
    response = call(client, "POST", f"/dmrv/projects/{project_id}/estimates/stratified", json=_body(period_id, area))
    body = response.json()
    assert body["result"]["status"] == "blocked"
    assert body["result"]["blockers"] == ["stratum_plots_below_minimum:B:1<2"]
    assert body["excluded_plots"] == [{"plot_code": "B2", "stratum": "B", "reasons": ["biomass_incomplete"]}]


def test_unknown_plot_wrong_area_and_visits_outside_the_period_block(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    _seed_plots(factory, project_id)
    _plot(factory, project_id, "OLD", [500, 500], date="2025-06-01")
    url = f"/dmrv/projects/{project_id}/estimates/stratified"
    strata = [{"key": "A", "area_ha": area * 0.5, "plot_codes": ["A1", "A2", "NOPE", "OLD"]},
              {"key": "B", "area_ha": area * 0.4, "plot_codes": ["B1", "B2"]}]
    body = call(client, "POST", url, json=_body(period_id, area, strata=strata)).json()
    blockers = body["result"]["blockers"]
    assert "plot_not_found:NOPE" in blockers and "strata_area_mismatch" in blockers
    assert {"plot_code": "OLD", "stratum": "A", "reasons": ["no_visit_in_period"]} in body["excluded_plots"]


def test_allometric_source_computes_from_dbh_and_reports_trees_it_cannot_compute(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    # model B = 0.1*D^2 kg. DBH 20 -> 40 kg; A1 two trees 20 cm = 80 kg -> 80*0.0125 = 1.0 Mg C/ha
    for code, dbh in {"A1": [20, 20], "A2": [20, 20, 20], "A3": [20] * 4, "B1": [20] * 6, "B2": [20] * 8}.items():
        _plot(factory, project_id, code, [None] * len(dbh), dbh=dbh)
    _plot(factory, project_id, "A4", [None], dbh=[60.0])  # outside the fitted range
    model = {"id": "demo", "form": "power_dbh", "params": {"a": 0.1, "b": 2.0}, "dbh_cm_min": 5, "dbh_cm_max": 40,
             "citation": "Persamaan sintetis untuk uji", "scope": "uji"}
    strata = [{"key": "A", "area_ha": area * 0.6, "plot_codes": ["A1", "A2", "A3", "A4"]},
              {"key": "B", "area_ha": area * 0.4, "plot_codes": ["B1", "B2"]}]
    body = call(client, "POST", f"/dmrv/projects/{project_id}/estimates/stratified",
                json=_body(period_id, area, strata=strata, biomass_source="allometric", allometric_model=model)).json()
    result = body["result"]
    assert result["status"] == "estimated" and result["n_plots"] == 5
    by = {r["key"]: r for r in result["strata"]}
    assert by["A"]["mean_mg_c_per_ha"] == pytest.approx((1.0 + 1.5 + 2.0) / 3)
    assert body["excluded_plots"] == [{"plot_code": "A4", "stratum": "A", "reasons": ["allometry:dbh_out_of_range:1_trees"]}]
    assert body["inputs"]["allometric_model"]["citation"] == "Persamaan sintetis untuk uji"


def test_request_validation_and_authorization(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    _seed_plots(factory, project_id)
    url = f"/dmrv/projects/{project_id}/estimates/stratified"
    bad_bodies = [
        {k: v for k, v in _body(period_id, area).items() if k != "confidence_level"},  # no hidden default
        _body(period_id, area, biomass_source="allometric"),  # model required
        _body(period_id, area, allometric_model={"id": "x"}),  # model not allowed for reported
        _body(period_id, area, strata=[{"key": "A", "area_ha": area, "plot_codes": ["A1", "A1"]}]),  # duplicate plot
        _body(period_id, area, confidence_level=0.99),
    ]
    for bad in bad_bodies:
        assert call(client, "POST", url, json=bad).status_code == 422
    assert call(client, "POST", url, viewer="user:1", json=_body(period_id, area)).status_code == 404  # not a member
    assert call(client, "POST", url, json=_body("missing-period", area)).status_code == 404


def test_planned_period_is_refused(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory, started=False)
    response = call(client, "POST", f"/dmrv/projects/{project_id}/estimates/stratified", json=_body(period_id, area))
    assert response.status_code == 409 and response.json()["code"] == "monitoring_period_not_started"
