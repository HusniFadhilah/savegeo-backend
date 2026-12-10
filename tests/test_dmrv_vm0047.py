"""VM0047 v1.1 equations, stock change, performance benchmark, removals, wood density, report."""
import datetime as dt
import math
import uuid

import pytest

from app.db.models.dmrv_field import SurveyPlot, SurveyVisit, TreeMeasurement
from app.db.models.dmrv_monitoring import DmrvMonitoringPeriod
from app.schemas.dmrv_vm0047 import BenchmarkRequest
from app.services.dmrv import allometry_library, benchmark, vm0047, wood_density
from app.services.dmrv.allometry import AllometryError
from app.services.dmrv.stock_change import compare
from tests.test_dmrv_estimate import _body, _plot, _project
from tests.test_dmrv_integrity import ienv  # noqa: F401 - pytest fixture
from tests.test_dmrv_projects import call, env as dmrv_env  # noqa: F401 - pytest fixture


# ---------------------------------------------------------------- equations

def test_control_weights_follow_equation_a1():
    assert vm0047.control_weights([0.0, math.log(2)]) == pytest.approx([2 / 3, 1 / 3])
    assert vm0047.control_weights([5000.0, 5000.0]) == pytest.approx([0.5, 0.5])  # no underflow
    with pytest.raises(vm0047.Vm0047Error):
        vm0047.control_weights([-1.0])


def test_sdm_is_zero_for_a_perfect_match_and_large_for_a_shifted_one():
    project = [1.0, 2.0, 3.0, 4.0]
    same = [[(1.0, v)] for v in project]
    assert vm0047.standardized_difference_of_means(project, same) == pytest.approx(0.0)
    shifted = [[(1.0, v + 1.0)] for v in project]
    variance = 5 / 3
    assert vm0047.standardized_difference_of_means(project, shifted) == pytest.approx(1 / math.sqrt(variance))


def test_weighted_slope_matches_ordinary_least_squares_for_equal_weights():
    points = [(0.1, t, y) for t, y in [(0, 1.0), (1, 2.9), (2, 5.2), (3, 6.8), (4, 9.1)]]
    got = vm0047.weighted_slope(points)
    assert got["slope"] == pytest.approx(2.01)
    stats = pytest.importorskip("scipy.stats")
    reference = stats.linregress([p[1] for p in points], [p[2] for p in points])
    assert got["se"] == pytest.approx(reference.stderr)
    assert got["p_value"] == pytest.approx(reference.pvalue, rel=1e-6)


def test_performance_benchmark_pathways():
    same = vm0047.performance_benchmark(1.0, 0.9, 0.5, 0.5, 0.01)
    assert same["pb"] == 1.0 and not same["significantly_different"]
    ratio = vm0047.performance_benchmark(1.0, 0.4, 0.05, 0.05, 0.001)
    assert ratio["pb"] == pytest.approx(0.4) and ratio["significantly_different"]
    assert vm0047.performance_benchmark(1.0, 0.4, 0.05, 0.05, 0.2)["pb"] == 0.0  # control slope not significant
    assert vm0047.performance_benchmark(1.0, -0.4, 0.05, 0.05, 0.001)["pb"] == 0.0  # negative control slope
    with pytest.raises(vm0047.Vm0047Error) as err:
        vm0047.performance_benchmark(-0.5, 0.4, 0.05, 0.05, 0.001)
    assert err.value.code == "project_slope_not_positive"


def test_uncertainty_deduction_and_equation_32():
    assert vm0047.uncertainty_deduction(10.0, 100.0, 2.0) == pytest.approx(0.10)
    assert vm0047.uncertainty_deduction(1.0, 100.0, 2.0) == 0.0
    assert vm0047.uncertainty_deduction(1000.0, 100.0, 2.0) == 1.0
    assert vm0047.uncertainty_deduction(10.0, -5.0, 2.0) == 0.0
    term = vm0047.cumulative_term(1000.0, 0.4, 0.1, 5.0, 20.0)
    assert term == pytest.approx(1000 * 0.6 * 0.9 - 25)
    assert vm0047.cumulative_term(-100.0, 0.4, 0.0, 0.0, 0.0) == pytest.approx(-100.0)  # a loss counts in full
    assert vm0047.removals(term, 100.0, 5) == pytest.approx(
        {"cr_t_co2e": term - 100, "cr_annualized_t_co2e_per_year": (term - 100) / 5})


# ---------------------------------------------------------------- stock change

def test_paired_change_uses_the_covariance_of_remeasured_plots():
    t0 = {"A": {"p1": 10.0, "p2": 12.0, "p3": 14.0}}
    t1 = {"A": {"p1": 15.0, "p2": 18.0, "p3": 21.0}}
    got = compare([("A", 100.0)], t0, t1)
    assert got["design"] == "paired" and got["mean_change_mg_c_per_ha"] == pytest.approx(6.0)
    # differences 5, 6, 7 -> variance 1, standard error sqrt(1/3)
    assert got["se_change_mg_c_per_ha"] == pytest.approx(math.sqrt(1 / 3))
    assert got["rho"] == pytest.approx(1.0) and got["df"] == pytest.approx(2.0)


def test_independent_plots_get_no_correlation_and_a_mix_is_blocked():
    t0 = {"A": {"p1": 10.0, "p2": 12.0, "p3": 14.0}}
    other = {"A": {"q1": 15.0, "q2": 18.0, "q3": 21.0}}
    got = compare([("A", 100.0)], t0, other)
    assert got["design"] == "independent" and got["rho"] == 0.0
    assert got["se_change_mg_c_per_ha"] == pytest.approx(math.sqrt(4 / 3 + 9 / 3))
    mixed = {"A": {"p1": 15.0, "q2": 18.0, "q3": 21.0}}
    assert compare([("A", 100.0)], t0, mixed) == {"status": "blocked", "blockers": ["mixed_plot_design:A"]}


# ---------------------------------------------------------------- performance benchmark

def _si_plots(n=30, k=2, project_slope=1.0, control_slope=0.4, control_offset=0.0, last_year=2, spread=0.05):
    def noise(a, b):
        return ((a * 7 + b * 3) % 5 - 2) * 0.05

    plots = []
    for i in range(n):
        base = 10.0 + (i % 10) * spread
        history = {-9: base - 2.0, -4: base - 1.0, 0: base}
        project = {**history, **{s: base + project_slope * s + noise(i, s) for s in range(1, last_year + 1)}}
        controls = [{
            "id": f"c{i}-{j}", "distance": 0.1 * (j + 1),
            "si": {**{y: v + control_offset for y, v in history.items()},
                   **{s: base + control_offset + control_slope * s + noise(i + j, s) for s in range(1, last_year + 1)}},
        } for j in range(k)]
        plots.append({"id": f"p{i}", "si": project, "controls": controls})
    return plots


def _benchmark_body(plots=None, **over):
    body = {
        "provider": {"name": "DSP uji", "metric": "canopy height", "metric_validation": "Validasi sintetis untuk uji",
                     "delivery_reference": "uji.csv", "declared_verra_vetted": False},
        "evaluation_year": 2, "covariate_years": [-9, -4, 0], "project_plots": plots or _si_plots(),
        "slope_error_method": "wls_residual",
    }
    body.update(over)
    return body


def _compute(plots=None, **over):
    return benchmark.compute(BenchmarkRequest(**_benchmark_body(plots, **over)))


def test_benchmark_recovers_the_ratio_of_the_two_slopes():
    got = _compute()
    assert got["status"] == "estimated", got
    assert got["project_slope"] == pytest.approx(1.0, abs=0.05) and got["control_slope"] == pytest.approx(0.4, abs=0.05)
    assert got["pb"] == pytest.approx(got["control_slope"] / got["project_slope"])
    assert all(row["valid"] for row in got["sdm"]) and got["k"] == 2
    assert "provider_not_declared_verra_vetted" in got["warnings"]


def test_pooled_regression_counts_between_plot_spread_as_error():
    """Eq. (A5)/(A6) pool every plot, so heterogeneous plots widen the slope error and nothing is credited."""
    got = _compute(_si_plots(spread=1.0))
    assert got["control_slope"] == pytest.approx(0.4, abs=0.05)
    assert not got["significantly_different"] and got["pb"] == 1.0


def test_benchmark_without_a_difference_gives_pb_one():
    assert _compute(_si_plots(control_slope=1.0))["pb"] == 1.0


@pytest.mark.parametrize("plots, over, blocker", [
    (_si_plots(n=29), {}, "project_plots_below_minimum:29<30"),
    (_si_plots(control_offset=5.0), {}, "match_invalid:-9"),
    (_si_plots(), {"covariate_years": [-9, -4, -2]}, "covariate_year_missing:t=0"),
    (_si_plots(), {"covariate_years": [-5, -4, 0]}, "covariate_year_missing:-10..-8"),
    (_si_plots(), {"evaluation_year": 3}, "complete_sets_below_minimum:3:0<30"),
])
def test_benchmark_blocks_instead_of_guessing(plots, over, blocker):
    got = _compute(plots, **over)
    assert got["status"] == "blocked" and blocker in got["blockers"], got


def test_benchmark_blocks_reused_controls_and_varying_k():
    plots = _si_plots()
    plots[1]["controls"][0]["id"] = plots[0]["controls"][0]["id"]
    plots[2]["controls"] = plots[2]["controls"][:1]
    assert set(_compute(plots)["blockers"]) >= {"control_plot_reused", "k_not_constant"}


# ---------------------------------------------------------------- wood density and library

def test_wood_density_lookup_never_falls_back_silently():
    found = wood_density.lookup("Pometia pinnata J.R.Forst.", region="South-East Asia (tropical)", allow_genus_mean=False)
    assert found["level"] == "species" and 0.4 < found["value"] < 0.9 and found["n_records"] >= 1
    assert wood_density.lookup("Pometia inexistens", region=None, allow_genus_mean=False) is None
    assert wood_density.lookup("Pometia inexistens", region=None, allow_genus_mean=True)["level"] == "genus"
    assert wood_density.lookup("Pometia", region=None, allow_genus_mean=False) is None
    assert wood_density.lookup(None, region=None, allow_genus_mean=True) is None


def test_library_equation_is_chave_2014_eq4():
    model = allometry_library.get("chave2014_eq4")
    assert model.biomass_kg(20.0, 15.0, 0.6) == pytest.approx(0.0673 * (0.6 * 20 ** 2 * 15) ** 0.976)
    for args, code in [((20.0, 15.0, None), "wood_density_missing"), ((4.0, 15.0, 0.6), "dbh_out_of_range"),
                       ((20.0, None, 0.6), "height_missing")]:
        with pytest.raises(AllometryError) as err:
            model.biomass_kg(*args)
        assert err.value.code == code
    with pytest.raises(AllometryError):
        allometry_library.get("komiyama2005")


# ---------------------------------------------------------------- endpoints

def test_library_wood_density_in_the_stratified_estimate(dmrv_env):  # noqa: F811
    client, factory = dmrv_env
    project_id, period_id, area = _project(client, factory)
    for code, n in {"A1": 1, "A2": 2, "A3": 3, "B1": 4, "B2": 5}.items():
        _plot(factory, project_id, code, [None] * n, dbh=[20.0] * n, height=[15.0] * n)
    with factory() as db:
        for tree in db.query(TreeMeasurement).all():
            tree.species = "Pometia pinnata"
        db.commit()
    url = f"/dmrv/projects/{project_id}/estimates/stratified"
    base = dict(biomass_source="allometric", allometric_model_id="chave2014_eq4")
    missing = call(client, "POST", url, json=_body(period_id, area, **base))
    assert missing.status_code == 422 and missing.json()["code"] == "wood_density_config_mismatch"
    config = {"use_gwdd_2009": True, "region": "South-East Asia (tropical)"}
    body = call(client, "POST", url, json=_body(period_id, area, wood_density=config, **base)).json()
    assert body["result"]["status"] == "estimated", body
    assert body["inputs"]["wood_density"]["species"]["Pometia pinnata"]["level"] == "species"
    assert body["inputs"]["wood_density"]["dataset_doi"] == "10.5061/dryad.234"
    with factory() as db:
        db.query(TreeMeasurement).filter(TreeMeasurement.tree_code == "T0").first().species = "Genus tidakada"
        db.commit()
    again = call(client, "POST", url, json=_body(period_id, area, wood_density=config, **base)).json()
    assert any("allometry:wood_density_missing:1_trees" in row["reasons"] for row in again["excluded_plots"])
    assert call(client, "GET", "/dmrv/allometry-library").json()["equations"][0]["id"] == "chave2014_eq4"


def _two_periods(client, factory):
    project_id, period_t, area = _project(client, factory)
    earlier = call(client, "POST", f"/dmrv/projects/{project_id}/monitoring-periods", key="est-period-0",
                   json={"name": "2024", "start_date": "2024-01-01", "end_date": "2024-12-31", "boundary_version": 1})
    assert earlier.status_code == 201, earlier.text
    with factory() as db:
        db.get(DmrvMonitoringPeriod, earlier.json()["id"]).status = "in_progress"
        db.commit()
    # same plots remeasured: biomass in 2026 is larger
    for code, (before, after) in {"A1": (800, 1700), "A2": (1000, 1990), "A3": (1200, 2410),
                                  "B1": (1600, 2600), "B2": (1760, 2800)}.items():
        _plot(factory, project_id, code, [before, before], date="2024-06-01")
        with factory() as db:
            plot = db.query(SurveyPlot).filter_by(project_id=project_id, plot_code=code).one()
            visit = SurveyVisit(id=str(uuid.uuid4()), plot_id=plot.id, visit_date=dt.date(2026, 6, 1))
            db.add(visit)
            db.flush()
            for i in range(2):
                db.add(TreeMeasurement(visit_id=visit.id, tree_code=f"T{i}", biomass_kg=after, status="live"))
            db.commit()
    return project_id, earlier.json()["id"], period_t, area


def test_stock_change_benchmark_removals_and_report_end_to_end(ienv):  # noqa: F811
    client, factory = ienv
    project_id, t0, t1, area = _two_periods(client, factory)
    base = f"/dmrv/projects/{project_id}"
    codes = {"A": ["A1", "A2", "A3"], "B": ["B1", "B2"]}
    change_body = {
        "period_t0_id": t0, "period_t_id": t1, "biomass_source": "reported",
        "strata": [{"key": k, "area_ha": area * w, "plot_codes_t0": codes[k], "plot_codes_t": codes[k]}
                   for k, w in (("A", 0.6), ("B", 0.4))],
        "root_shoot_ratio": {"value": 0.2, "source": "Nilai sintetis untuk uji"},
    }
    change = call(client, "POST", f"{base}/estimates/stock-change", json=change_body)
    assert change.status_code == 201, change.text
    result = change.json()["result"]
    assert result["status"] == "estimated" and result["design"] == "paired", result
    # plot density (Mg C/ha) = total kg / 1000 / 0.04 ha * 0.47
    factor = 2 / 1000 / 0.04 * 0.47
    mean_change = 0.6 * (900 + 990 + 1210) / 3 * factor + 0.4 * (1000 + 1040) / 2 * factor
    assert result["mean_change_mg_c_per_ha"] == pytest.approx(mean_change)
    assert result["delta_c_t_co2e"] == pytest.approx(mean_change * area * 1.2 * 44 / 12)
    assert call(client, "POST", f"{base}/estimates/stock-change", json=change_body).status_code == 200

    bench = call(client, "POST", f"{base}/performance-benchmarks", json=_benchmark_body())
    assert bench.status_code == 201, bench.text
    pb = bench.json()["result"]["pb"]

    removal_body = {
        "stock_change_snapshot_id": change.json()["snapshot_id"], "benchmark_snapshot_id": bench.json()["snapshot_id"],
        "leakage": {"value_t_co2e": 1.0, "source": "Nilai sintetis untuk uji"},
        "project_emissions": {"value_t_co2e": 0.0, "source": "Nilai sintetis untuk uji"},
        "interval_years": 2, "first_verification": True,
    }
    removal = call(client, "POST", f"{base}/estimates/removals", json=removal_body)
    assert removal.status_code == 201, removal.text
    got = removal.json()["result"]
    expected = result["delta_c_t_co2e"] * (1 - pb) * (1 - result["unc_fraction"]) - 1.0
    assert got["cr_t_co2e"] == pytest.approx(expected)
    assert got["cr_annualized_t_co2e_per_year"] == pytest.approx(expected / 2)
    assert got["buffer_applied"] is False and got["warnings"] == []

    report = call(client, "GET", f"{base}/monitoring-report")
    assert report.status_code == 200 and report.headers["content-type"].startswith("text/markdown")
    assert removal.json()["snapshot_hash"] in report.text and "Bukan laporan terverifikasi" in report.text
    assert "Hasil tidak tersedia." in report.text  # no single-period estimate was made

    wrong_kind = {**removal_body, "stock_change_snapshot_id": bench.json()["snapshot_id"]}
    assert call(client, "POST", f"{base}/estimates/removals", json=wrong_kind).status_code == 404
    assert call(client, "GET", f"{base}/monitoring-report", viewer="user:1").status_code == 404
    reversed_periods = {**change_body, "period_t0_id": t1, "period_t_id": t0}
    blocked = call(client, "POST", f"{base}/estimates/stock-change", json=reversed_periods).json()["result"]
    assert "periods_overlap_or_out_of_order" in blocked["blockers"]
