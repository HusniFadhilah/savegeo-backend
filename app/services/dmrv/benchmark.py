"""Dynamic performance benchmark from stocking-index (SI) series (VM0047 v1.1 Appendix 1).

SaveGeo does not select control plots or compute SI here. Both arrive from a data
service provider (DSP) or from the proponent's own processing, with the matching
distance of every control. This module checks the matching rules and computes
Eq. (A1)-(A8). It cannot check the donor-pool rules of Table A1 (jurisdiction,
ecoregion, policy, tenure, 100 km radius) or the 75 percent in-boundary rule.

INTERPRETATION of Eq. (A3)/(A4): the denominator is the number of matched sets
summed over every year in the analysis, so all project observations weigh the
same, as the text of A1.4 step 5 says they should.

Because the regression pools every plot, differences in SI level between plots end up in
the residual error computed here. Heterogeneous plots therefore tend towards PB = 1.
A provider may estimate the slope error differently and pass it as ``provided``.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.schemas.dmrv_vm0047 import BenchmarkRequest
from app.services.dmrv import snapshots, vm0047
from app.services.dmrv.authz import Principal, authorize

KIND = "performance_benchmark"


def _matching_blockers(request: BenchmarkRequest) -> list[str]:
    blockers: list[str] = []
    plots = request.project_plots
    if len(plots) < vm0047.MIN_PROJECT_PLOTS:
        blockers.append(f"project_plots_below_minimum:{len(plots)}<{vm0047.MIN_PROJECT_PLOTS}")
    if len({len(p.controls) for p in plots}) > 1:
        blockers.append("k_not_constant")
    control_ids = [c.id for p in plots for c in p.controls]
    if len(set(control_ids)) != len(control_ids):
        blockers.append("control_plot_reused")  # matching is without replacement
    years = set(request.covariate_years)
    if 0 not in years:
        blockers.append("covariate_year_missing:t=0")
    if not any(-10 <= y <= -8 for y in years):
        blockers.append("covariate_year_missing:-10..-8")
    if not any(-8 < y <= -1 for y in years):
        blockers.append("covariate_year_missing:-8..-1")
    if any(y > 0 for y in years):
        blockers.append("covariate_year_after_project_start")
    for year in sorted(years):
        missing = sum(1 for p in plots if year not in p.si or any(year not in c.si for c in p.controls))
        if missing:
            blockers.append(f"covariate_si_missing:{year}:{missing}_matched_sets")
    return blockers


def compute(request: BenchmarkRequest) -> dict:
    blockers = _matching_blockers(request)
    if blockers:
        return {"status": "blocked", "blockers": blockers}
    plots = request.project_plots
    weights = {p.id: vm0047.control_weights([c.distance for c in p.controls]) for p in plots}

    sdm = []
    for year in sorted(set(request.covariate_years)):
        value = vm0047.standardized_difference_of_means(
            [p.si[year] for p in plots],
            [[(w, c.si[year]) for w, c in zip(weights[p.id], p.controls)] for p in plots],
        )
        sdm.append({"year": year, "sdm": value if value != float("inf") else None, "valid": value <= vm0047.SDM_LIMIT})
    failed = [f"match_invalid:{row['year']}" for row in sdm if not row["valid"]]
    if failed:
        return {"status": "blocked", "blockers": failed, "sdm": sdm}

    t = request.evaluation_year
    complete = {s: [p for p in plots if s in p.si and all(s in c.si for c in p.controls)] for s in range(0, t + 1)}
    counts = {str(s): len(v) for s, v in complete.items()}
    for s in (0, t):
        if len(complete[s]) < vm0047.MIN_PROJECT_PLOTS:
            blockers.append(f"complete_sets_below_minimum:{s}:{len(complete[s])}<{vm0047.MIN_PROJECT_PLOTS}")
    if blockers:
        return {"status": "blocked", "blockers": blockers, "sdm": sdm, "complete_sets_by_year": counts}

    total = sum(len(v) for v in complete.values())
    project_points = [(1.0 / total, float(s), p.si[s]) for s, members in complete.items() for p in members]
    control_points = [
        (w / total, float(s), c.si[s]) for s, members in complete.items() for p in members
        for w, c in zip(weights[p.id], p.controls)
    ]
    warnings = [
        f"year_{s}_below_{vm0047.MIN_PROJECT_PLOTS}_matched_sets" for s, members in complete.items()
        if len(members) < vm0047.MIN_PROJECT_PLOTS
    ]
    if not request.provider.declared_verra_vetted:
        warnings.append("provider_not_declared_verra_vetted")
    try:
        project = vm0047.weighted_slope(project_points)
        control = vm0047.weighted_slope(control_points)
        if request.slope_errors is not None:
            se_p, se_c = request.slope_errors.se_project, request.slope_errors.se_control
            p_control = request.slope_errors.p_control
        else:
            se_p, se_c, p_control = project["se"], control["se"], control["p_value"]
            warnings.append("slope_error_from_wls_residuals_ignores_repeated_measures")
            if se_p is None or se_c is None:
                raise vm0047.Vm0047Error("slope_error_needs_three_observations")
        pb = vm0047.performance_benchmark(project["slope"], control["slope"], se_p, se_c, p_control)
    except vm0047.Vm0047Error as exc:
        return {"status": "blocked", "blockers": [exc.code], "sdm": sdm, "complete_sets_by_year": counts}
    return {
        "status": "estimated", "evaluation_year": t, "k": len(plots[0].controls), "n_project_plots": len(plots),
        "sdm": sdm, "complete_sets_by_year": counts,
        "project_slope": project["slope"], "control_slope": control["slope"],
        "se_project": se_p, "se_control": se_c, "p_control": p_control,
        "z": pb["z"], "significantly_different": pb["significantly_different"],
        "control_slope_applied": pb["control_slope_applied"], "pb": pb["pb"], "warnings": warnings,
        "qualification": (
            "Tolok ukur kinerja dihitung dari SI yang diserahkan pemanggil. Aturan donor pool, pemilihan kontrol, dan "
            "mutu metrik SI tidak diperiksa sistem; belum divalidasi VVB."
        ),
    }


def run(db: Session, *, project_id: str, principal: Principal, request: BenchmarkRequest, request_id: str | None):
    authorize(db, project_id, principal, "field.summary.run")
    outputs = {"result": compute(request)}
    inputs = {
        "algorithm": vm0047.ALGORITHM, "methodology": vm0047.VERSION, "methodology_source": vm0047.SOURCE_URL,
        "request": request.model_dump(mode="json"),
    }
    return snapshots.freeze(db, project_id=project_id, principal=principal, kind=KIND, inputs=inputs, outputs=outputs,
                            action="estimate.benchmark.create", audit_after={"status": outputs["result"]["status"]},
                            request_id=request_id)
