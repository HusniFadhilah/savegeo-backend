"""Carbon stock change between two monitoring periods (VM0047 v1.1 Eq. 1, 3, 4 and 28).

Only woody biomass is covered: aboveground, plus belowground when a sourced root:shoot
ratio is given. Non-woody biomass, dead wood, litter and soil carbon are not included.

Plots must be either all remeasured (paired, rho > 0 allowed) or all different
(independent, rho = 0). A mix is blocked: Appendix 3 covers switching designs
between periods, not mixing them within one.

INTERPRETATION: for a stratified design rho is the effective correlation
Cov(mean_t0, mean_t) / (SE_t0 * SE_t), and the degrees of freedom for T are
Satterthwaite's; VM0047 defines neither.
"""
from __future__ import annotations

from typing import cast

import math

from sqlalchemy.orm import Session

from app.schemas.dmrv_estimate import StratifiedEstimateRequest, StratumIn
from app.schemas.dmrv_vm0047 import StockChangeRequest
from app.services.dmrv import estimate, snapshots, vm0047
from app.services.dmrv.authz import Principal, authorize
from app.services.dmrv.estimator import MIN_PLOTS_PER_STRATUM, t_quantile

KIND = "stock_change"


def _side(db: Session, project_id: str, request: StockChangeRequest, period_id: str, attr: str) -> tuple[dict, dict]:
    sub = StratifiedEstimateRequest(
        monitoring_period_id=period_id,
        strata=[StratumIn(key=s.key, area_ha=s.area_ha, plot_codes=getattr(s, attr)) for s in request.strata],
        confidence_level=vm0047.UNCERTAINTY_CONFIDENCE,
        biomass_source=request.biomass_source,
        allometric_model=request.allometric_model,
        allometric_model_id=request.allometric_model_id,
        wood_density=request.wood_density,
        carbon_fraction=vm0047.CARBON_FRACTION,
        area_tolerance=request.area_tolerance,
        coordinate_tolerance_m=request.coordinate_tolerance_m,
        coordinate_exceptions=request.coordinate_exceptions,
    )
    return estimate.evaluate(db, project_id, sub)


def compare(strata_areas: list[tuple[str, float]], values_t0: dict[str, dict[str, float]],
            values_t: dict[str, dict[str, float]]) -> dict:
    """Pure comparison of per-plot densities (stratum -> plot code -> Mg C/ha)."""
    total = sum(a for _, a in strata_areas)
    overlap = {k: set(values_t0.get(k, {})) & set(values_t.get(k, {})) for k, _ in strata_areas}
    paired = all(set(values_t0.get(k, {})) == set(values_t.get(k, {})) for k, _ in strata_areas)
    independent = all(not overlap[k] for k, _ in strata_areas)
    if not (paired or independent):
        mixed = sorted(k for k, _ in strata_areas if set(values_t0.get(k, {})) != set(values_t.get(k, {})))
        return {"status": "blocked", "blockers": [f"mixed_plot_design:{k}" for k in mixed]}

    blockers, rows = [], []
    mean0 = mean1 = var0 = var1 = cov = 0.0
    terms: list[tuple[float, int]] = []  # (variance contribution, n) for Satterthwaite
    for key, area in strata_areas:
        a, b = values_t0.get(key, {}), values_t.get(key, {})
        if min(len(a), len(b)) < MIN_PLOTS_PER_STRATUM:
            blockers.append(f"stratum_plots_below_minimum:{key}:{min(len(a), len(b))}<{MIN_PLOTS_PER_STRATUM}")
            continue
        w = area / total
        ya = math.fsum(a.values()) / len(a)
        yb = math.fsum(b.values()) / len(b)
        s2a = math.fsum((v - ya) ** 2 for v in a.values()) / (len(a) - 1)
        s2b = math.fsum((v - yb) ** 2 for v in b.values()) / (len(b) - 1)
        mean0 += w * ya
        mean1 += w * yb
        var0 += w * w * s2a / len(a)
        var1 += w * w * s2b / len(b)
        if paired:
            sab = math.fsum((a[c] - ya) * (b[c] - yb) for c in a) / (len(a) - 1)
            cov += w * w * sab / len(a)
            terms.append((w * w * max(0.0, s2a + s2b - 2 * sab) / len(a), len(a)))
        else:
            terms.append((w * w * s2a / len(a), len(a)))
            terms.append((w * w * s2b / len(b), len(b)))
        rows.append({"key": key, "area_ha": area, "weight": w, "n_t0": len(a), "n_t": len(b),
                     "mean_t0_mg_c_per_ha": ya, "mean_t_mg_c_per_ha": yb})
    if blockers:
        return {"status": "blocked", "blockers": blockers}

    se0, se1 = math.sqrt(var0), math.sqrt(var1)
    rho = max(-1.0, min(1.0, cov / (se0 * se1))) if paired and se0 > 0 and se1 > 0 else 0.0
    se_diff = vm0047.standard_error_of_change(se0, se1, rho)
    variance = math.fsum(v for v, _ in terms)
    if variance <= 0 or se_diff <= 0:
        return {"status": "blocked", "blockers": ["zero_variance_of_change"]}
    df = variance ** 2 / math.fsum(v * v / (n - 1) for v, n in terms)
    return {
        "status": "estimated", "design": "paired" if paired else "independent", "total_area_ha": total, "strata": rows,
        "mean_t0_mg_c_per_ha": mean0, "mean_t_mg_c_per_ha": mean1, "mean_change_mg_c_per_ha": mean1 - mean0,
        "se_t0_mg_c_per_ha": se0, "se_t_mg_c_per_ha": se1, "rho": rho, "se_change_mg_c_per_ha": se_diff,
        "df": df, "t_value": t_quantile(0.5 + vm0047.UNCERTAINTY_CONFIDENCE / 2.0, df),
    }


def evaluate(db: Session, project_id: str, request: StockChangeRequest) -> tuple[dict, dict]:
    in0, out0 = _side(db, project_id, request, request.period_t0_id, "plot_codes_t0")
    in1, out1 = _side(db, project_id, request, request.period_t_id, "plot_codes_t")
    blockers: list[str] = []
    for label, side in (("t0", out0), ("t", out1)):
        if side["result"]["status"] != "estimated":
            blockers.extend(f"{label}:{b}" for b in side["result"]["blockers"])
    if in0["period"]["end_date"] >= in1["period"]["start_date"]:
        blockers.append("periods_overlap_or_out_of_order")
    if not in0["boundary"] or not in1["boundary"] or in0["boundary"]["checksum"] != in1["boundary"]["checksum"]:
        blockers.append("boundary_changed_between_periods")

    def _values(inputs: dict) -> dict[str, dict[str, float]]:
        grouped: dict[str, dict[str, float]] = {}
        for row in inputs["plots_used"]:
            grouped.setdefault(row["stratum"], {})[row["plot_code"]] = row["carbon_mg_c_per_ha"]
        return grouped

    areas = [(s.key, s.area_ha) for s in request.strata]
    result = {"status": "blocked", "blockers": sorted(set(blockers))} if blockers else compare(areas, _values(in0), _values(in1))
    ratio = request.root_shoot_ratio.value if request.root_shoot_ratio else 0.0
    if result["status"] == "estimated":
        total_area_ha = cast(float, result["total_area_ha"])
        mean_change_mg_c_per_ha = cast(float, result["mean_change_mg_c_per_ha"])
        se_change_mg_c_per_ha = cast(float, result["se_change_mg_c_per_ha"])
        t_value = cast(float, result["t_value"])
        factor = total_area_ha * (1.0 + ratio) * vm0047.CO2_PER_C  # Eq. (3), (4), (1)
        change = mean_change_mg_c_per_ha * factor
        se = se_change_mg_c_per_ha * factor
        result.update({
            "delta_c_t_co2e": change,
            "se_delta_c_t_co2e": se,
            "unc_fraction": vm0047.uncertainty_deduction(se, change, t_value),
            "relative_half_width": (t_value * se / change) if change > 0 else None,
            "pools": ["aboveground_woody", *(["belowground_woody"] if request.root_shoot_ratio else [])],
            "warnings": ([] if change > 0 else ["stock_change_not_positive"])
            + ([] if request.root_shoot_ratio else ["belowground_excluded_no_root_shoot_ratio"]),
            "qualification": (
                "Perubahan stok biomassa berkayu dari plot terukur menurut persamaan VM0047 v1.1. Tidak memuat "
                "tolok ukur kinerja, kebocoran, emisi proyek, atau buffer; bukan klaim kredit karbon."
            ),
        })
    inputs = {
        "algorithm": vm0047.ALGORITHM, "methodology": vm0047.VERSION, "methodology_source": vm0047.SOURCE_URL,
        "request": request.model_dump(mode="json"), "carbon_fraction": vm0047.CARBON_FRACTION,
        "root_shoot_ratio": ratio, "allometric_model": in1["allometric_model"], "boundary": in1["boundary"],
        "wood_density_t0": in0["wood_density"], "wood_density_t": in1["wood_density"],
        "period_t0": in0["period"], "period_t": in1["period"],
        "plots_used_t0": in0["plots_used"], "plots_used_t": in1["plots_used"],
        "coordinate_qa_t0": in0["coordinate_qa"], "coordinate_qa_t": in1["coordinate_qa"],
    }
    outputs = {"result": result, "excluded_plots_t0": out0["excluded_plots"], "excluded_plots_t": out1["excluded_plots"]}
    return inputs, outputs


def run(db: Session, *, project_id: str, principal: Principal, request: StockChangeRequest, request_id: str | None):
    authorize(db, project_id, principal, "field.summary.run")
    inputs, outputs = evaluate(db, project_id, request)
    return snapshots.freeze(db, project_id=project_id, principal=principal, kind=KIND, inputs=inputs, outputs=outputs,
                            action="estimate.stock_change.create", audit_after={"status": outputs["result"]["status"]},
                            request_id=request_id)
