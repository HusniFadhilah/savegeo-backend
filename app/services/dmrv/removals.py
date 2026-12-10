"""Estimated removals for one monitoring interval (VM0047 v1.1 Eq. 32 and 34).

Combines a frozen stock-change snapshot with a frozen performance benchmark and the
caller's sourced leakage (VMD0054) and project emissions. The result is an
estimate before the non-permanence buffer and before validation/verification.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.schemas.dmrv_vm0047 import RemovalRequest
from app.services.dmrv import benchmark, snapshots, stock_change, vm0047
from app.services.dmrv.authz import Principal, authorize

KIND = "removal_estimate"


def evaluate(db: Session, project_id: str, request: RemovalRequest) -> tuple[dict, dict]:
    change = snapshots.get_of_kind(db, project_id, request.stock_change_snapshot_id, stock_change.KIND)
    bench = snapshots.get_of_kind(db, project_id, request.benchmark_snapshot_id, benchmark.KIND)
    previous = None
    if request.previous_removal_snapshot_id is not None:
        previous = snapshots.get_of_kind(db, project_id, request.previous_removal_snapshot_id, KIND)

    c, b = change.outputs["result"], bench.outputs["result"]
    blockers = []
    if c["status"] != "estimated":
        blockers.append("stock_change_blocked")
    if b["status"] != "estimated":
        blockers.append("benchmark_blocked")
    if previous is not None:
        if previous.outputs["result"]["status"] != "estimated":
            blockers.append("previous_removal_blocked")
        elif previous.inputs["period_t0"]["id"] != change.inputs["period_t0"]["id"]:
            blockers.append("baseline_period_differs_from_previous")

    inputs = {
        "algorithm": vm0047.ALGORITHM, "methodology": vm0047.VERSION, "methodology_source": vm0047.SOURCE_URL,
        "request": request.model_dump(mode="json"),
        "stock_change_hash": change.snapshot_hash, "benchmark_hash": bench.snapshot_hash,
        "previous_hash": previous.snapshot_hash if previous else None,
        "period_t0": change.inputs["period_t0"], "period_t": change.inputs["period_t"],
    }
    if blockers:
        return inputs, {"result": {"status": "blocked", "blockers": blockers}}

    warnings = []
    years = int(change.inputs["period_t"]["end_date"][:4]) - int(change.inputs["period_t0"]["end_date"][:4])
    if years != b["evaluation_year"]:
        warnings.append(f"benchmark_year_{b['evaluation_year']}_differs_from_stock_interval_{years}")
    term = vm0047.cumulative_term(c["delta_c_t_co2e"], b["pb"], c["unc_fraction"],
                                  request.project_emissions.value_t_co2e, request.leakage.value_t_co2e)
    previous_term = previous.outputs["result"]["cumulative_term_t_co2e"] if previous else 0.0
    values = vm0047.removals(term, previous_term, request.interval_years)
    eligible = True
    if c["relative_half_width"] is not None and c["relative_half_width"] > 1.0:  # section 8.5
        eligible = False
        values = {"cr_t_co2e": 0.0, "cr_annualized_t_co2e_per_year": 0.0}
        warnings.append("not_eligible_half_width_over_100pct")
    if values["cr_t_co2e"] < 0:
        warnings.append("negative_removals_loss_or_reversal")
    result = {
        "status": "estimated", "delta_c_t_co2e": c["delta_c_t_co2e"], "pb": b["pb"], "unc_fraction": c["unc_fraction"],
        "leakage_t_co2e": request.leakage.value_t_co2e,
        "project_emissions_t_co2e": request.project_emissions.value_t_co2e,
        "cumulative_term_t_co2e": term, "previous_cumulative_term_t_co2e": previous_term,
        "eligible_for_crediting_by_uncertainty": eligible, **values, "warnings": warnings,
        "buffer_applied": False,
        "qualification": (
            "Estimasi serapan menurut Persamaan 32 VM0047 v1.1, sebelum buffer non-permanensi dan sebelum validasi "
            "atau verifikasi VVB. Bukan kredit karbon dan tidak boleh diperdagangkan."
        ),
    }
    return inputs, {"result": result}


def run(db: Session, *, project_id: str, principal: Principal, request: RemovalRequest, request_id: str | None):
    authorize(db, project_id, principal, "field.summary.run")
    inputs, outputs = evaluate(db, project_id, request)
    return snapshots.freeze(db, project_id=project_id, principal=principal, kind=KIND, inputs=inputs, outputs=outputs,
                            action="estimate.removal.create", audit_after={"status": outputs["result"]["status"]},
                            request_id=request_id)
