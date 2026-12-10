"""Coordinate quality checks for survey plots and the gate they put on estimates (T-7)."""
import pytest
from sqlalchemy import select

from app.db.models.dmrv_field import SurveyPlot, TreeMeasurement
from app.services.dmrv import coordinate_qa
from tests.test_dmrv_estimate import _body, _project, _seed_plots, dmrv_env  # noqa: F401 - pytest fixture
from tests.test_dmrv_field_api import project, upload
from tests.test_dmrv_projects import SQUARE, call, env  # noqa: F401 - pytest fixture


def _p(code, lat, lon, **over):
    return {"plot_code": code, "latitude": lat, "longitude": lon, "area_m2": 400.0, "conflict": False, **over}


def _codes(issues, plot_code):
    return {i["code"] for i in issues if i["plot_code"] == plot_code}


def test_plots_inside_and_apart_have_no_issues():
    plots = [_p("A", -6.995, 110.002), _p("B", -6.995, 110.006)]
    assert coordinate_qa.assess(plots, SQUARE, tolerance_m=20) == []


def test_missing_outside_swapped_duplicate_close_and_conflict_are_reported():
    plots = [
        _p("MISSING", None, None),
        _p("OUT", -6.9, 110.002),
        _p("SWAP", 110.002, -6.995),
        _p("DUP1", -6.995, 110.003),
        _p("DUP2", -6.995, 110.003),
        _p("NEAR1", -6.993, 110.005),
        _p("NEAR2", -6.993, 110.0051),  # about 11 m: two 400 m2 circles overlap
        _p("CONF", -6.992, 110.008, conflict=True),
    ]
    issues = coordinate_qa.assess(plots, SQUARE, tolerance_m=20)
    assert _codes(issues, "MISSING") == {"missing_coordinates"}
    assert _codes(issues, "OUT") == {"outside_boundary"}
    assert _codes(issues, "SWAP") == {"lat_lon_swapped"}
    assert _codes(issues, "DUP1") == _codes(issues, "DUP2") == {"duplicate_coordinates"}
    assert _codes(issues, "NEAR1") == _codes(issues, "NEAR2") == {"plots_too_close"}
    assert _codes(issues, "CONF") == {"coordinate_conflict"}
    severity = {i["code"]: i["severity"] for i in issues}
    assert severity["missing_coordinates"] == severity["plots_too_close"] == "warning"
    assert {severity[c] for c in ("outside_boundary", "lat_lon_swapped", "duplicate_coordinates", "coordinate_conflict")} == {"error"}


def test_tolerance_allows_gps_error_just_outside_the_boundary():
    plots = [_p("EDGE", -6.995, 110.0101)]  # about 11 m east of the boundary
    assert coordinate_qa.assess(plots, SQUARE, tolerance_m=20) == []
    assert _codes(coordinate_qa.assess(plots, SQUARE, tolerance_m=5), "EDGE") == {"outside_boundary"}


def test_import_flags_a_second_position_for_the_same_plot(env):  # noqa: F811
    client, factory = env
    pid = project(client)
    assert upload(client, pid, mode="atomic").status_code == 201
    moved = "1,2025,1,Asem,70,22.28,892,205.4,-7.0600,110.4396\n"  # about 800 m from the stored position
    response = upload(client, pid, body=moved, key="f-2", mode="atomic")
    assert response.status_code == 201, response.text
    assert "coordinate_conflict" in [i["code"] for i in response.json()["issues"]]
    with factory() as db:
        plot = db.execute(select(SurveyPlot).where(SurveyPlot.plot_code == "1")).scalar_one()
        assert plot.latitude == pytest.approx(-7.0527)  # the stored position is never overwritten
        flags = [f for t in db.execute(select(TreeMeasurement)).scalars() for f in t.qa_flags]
        assert flags.count("coordinate_conflict") == 1


def _place(factory, project_id, positions):
    with factory() as db:
        for plot in db.execute(select(SurveyPlot).where(SurveyPlot.project_id == project_id)).scalars():
            plot.latitude, plot.longitude = positions[plot.plot_code]
        db.commit()


GOOD_POSITIONS = {"A1": (-6.998, 110.002), "A2": (-6.996, 110.002), "A3": (-6.994, 110.002),
                  "B1": (-6.998, 110.006), "B2": (-6.996, 110.006)}


def test_estimate_is_blocked_by_a_bad_position_until_an_exception_is_justified(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    _seed_plots(factory, project_id)
    _place(factory, project_id, {**GOOD_POSITIONS, "A3": (-6.9, 110.002)})
    url = f"/dmrv/projects/{project_id}/estimates/stratified"
    blocked = call(client, "POST", url, json=_body(period_id, area)).json()
    assert blocked["result"] == {"status": "blocked", "blockers": ["coordinate_qa:outside_boundary:A3"]}
    reason = "Koordinat sumber salah ketik; lokasi plot dikonfirmasi tim lapangan."
    allowed = call(client, "POST", url, json=_body(period_id, area, coordinate_exceptions=[
        {"plot_code": "A3", "code": "outside_boundary", "reason": reason}])).json()
    assert allowed["result"]["status"] == "estimated"
    recorded = allowed["inputs"]["coordinate_qa"]
    assert recorded["exceptions"] == [{"plot_code": "A3", "code": "outside_boundary", "reason": reason}]
    assert [i["code"] for i in recorded["issues"]] == ["outside_boundary"]


def test_missing_coordinates_do_not_block_but_are_recorded(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    _seed_plots(factory, project_id)
    body = call(client, "POST", f"/dmrv/projects/{project_id}/estimates/stratified", json=_body(period_id, area)).json()
    assert body["result"]["status"] == "estimated"
    assert {i["code"] for i in body["inputs"]["coordinate_qa"]["issues"]} == {"missing_coordinates"}


def test_exception_needs_a_real_reason(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    response = call(client, "POST", f"/dmrv/projects/{project_id}/estimates/stratified", json=_body(
        period_id, area, coordinate_exceptions=[{"plot_code": "A3", "code": "outside_boundary", "reason": "ok"}]))
    assert response.status_code == 422


def test_qa_endpoint_lists_issues_against_the_latest_boundary(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, _, _ = _project(client, factory)
    _seed_plots(factory, project_id)
    _place(factory, project_id, {**GOOD_POSITIONS, "B2": GOOD_POSITIONS["B1"]})
    body = call(client, "GET", f"/dmrv/projects/{project_id}/plot-coordinate-qa").json()
    assert body["boundary_version"] == 1 and body["n_plots"] == 5 and body["n_errors"] == 2
    assert {(i["plot_code"], i["code"]) for i in body["issues"]} == {("B1", "duplicate_coordinates"), ("B2", "duplicate_coordinates")}
    assert call(client, "GET", f"/dmrv/projects/{project_id}/plot-coordinate-qa", viewer="admin:2").status_code == 404
