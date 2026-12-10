"""Project model gate: a model's predictions against the project's own field plots (finding T-8).

Observed values come from a frozen stratified estimate, so the caller cannot retype
them, and every plot of that estimate needs a prediction, so poor plots cannot be
dropped. Predictions and the independence of the plots are the caller's statements:
the gate records them and does not prove them. Passing allows screening use only.
"""
from __future__ import annotations

import math

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.dmrv_job import DmrvSnapshot
from app.schemas.dmrv_gate import ModelGateRequest
from app.services.dmrv import estimate, snapshots
from app.services.dmrv.authz import Principal, authorize
from app.services.dmrv.estimator import t_quantile
from app.services.dmrv.integrity_calculations import metrics

KIND = "model_gate"
ALGORITHM = "model_gate_v1"


def evaluate_pairs(pairs: list[tuple[float, float]], thresholds: dict) -> dict:
    """``pairs`` are (observed, predicted) carbon densities in Mg C/ha."""
    n = len(pairs)
    if n < thresholds["min_plots"]:
        return {"status": "blocked", "blockers": [f"plots_below_minimum:{n}<{thresholds['min_plots']}"]}
    observed = np.array([o for o, _ in pairs], dtype=float)
    predicted = np.array([p for _, p in pairs], dtype=float)
    mean_observed = float(observed.mean())
    if mean_observed <= 0:
        return {"status": "blocked", "blockers": ["mean_observed_not_positive"]}
    stats = metrics(observed, predicted)
    half_width = t_quantile(0.95, n - 1) * float(np.std(predicted - observed, ddof=1)) / math.sqrt(n)
    relative_bias = stats["bias"] / mean_observed
    relative_rmse = stats["rmse"] / mean_observed
    failures = []
    if abs(relative_bias) > thresholds["max_abs_relative_bias"]:
        failures.append("relative_bias_above_limit")
    if relative_rmse > thresholds["max_relative_rmse"]:
        failures.append("relative_rmse_above_limit")
    if stats["r2"] is None or stats["r2"] <= 0:  # no better than predicting the plot mean
        failures.append("r2_not_above_zero")
    return {
        "status": "failed" if failures else "passed", "failures": failures, "n_plots": n,
        "mean_observed_mg_c_per_ha": mean_observed,
        "bias_mg_c_per_ha": stats["bias"], "relative_bias": relative_bias,
        "bias_interval_90": {"half_width": half_width, "lower": stats["bias"] - half_width,
                             "upper": stats["bias"] + half_width},
        "rmse_mg_c_per_ha": stats["rmse"], "relative_rmse": relative_rmse,
        "mae_mg_c_per_ha": stats["mae"], "r2": stats["r2"],
        "qualification": "Perbandingan pada plot proyek dengan ambang yang dinyatakan pemohon; hanya untuk "
                         "pemakaian skrining, bukan validasi independen dan bukan dasar angka kredit.",
    }


def evaluate(db: Session, project_id: str, request: ModelGateRequest) -> tuple[dict, dict]:
    source = snapshots.get_of_kind(db, project_id, request.estimate_snapshot_id, estimate.KIND)
    observed = {row["plot_code"]: row["carbon_mg_c_per_ha"] for row in source.inputs["plots_used"]}
    predicted = {p.plot_code: p.predicted_mg_c_per_ha for p in request.predictions}
    blockers = [f"prediction_for_unknown_plot:{c}" for c in predicted.keys() - observed.keys()]
    blockers += [f"prediction_missing:{c}" for c in observed.keys() - predicted.keys()]
    if source.outputs["result"]["status"] != "estimated":
        blockers.append("source_estimate_blocked")
    pairs = [{"plot_code": c, "observed_mg_c_per_ha": observed[c], "predicted_mg_c_per_ha": predicted[c]}
             for c in sorted(observed.keys() & predicted.keys())]
    thresholds = request.thresholds.model_dump()
    result = ({"status": "blocked", "blockers": sorted(blockers)} if blockers else evaluate_pairs(
        [(p["observed_mg_c_per_ha"], p["predicted_mg_c_per_ha"]) for p in pairs], thresholds))
    inputs = {
        "algorithm": ALGORITHM, "model": request.model.model_dump(), "validation_design": request.validation_design,
        "design_note": request.design_note, "thresholds": thresholds,
        "estimate_snapshot": {"id": source.id, "snapshot_hash": source.snapshot_hash}, "pairs": pairs,
    }
    return inputs, {"result": result}


def run(db: Session, *, project_id: str, principal: Principal, request: ModelGateRequest, request_id: str | None):
    authorize(db, project_id, principal, "field.summary.run")
    inputs, outputs = evaluate(db, project_id, request)
    return snapshots.freeze(db, project_id=project_id, principal=principal, kind=KIND, inputs=inputs, outputs=outputs,
                            action="model_gate.create", request_id=request_id,
                            audit_after={"status": outputs["result"]["status"], "model": request.model.name})


def summary_for(db: Session, project_id: str, model_pin: dict | None) -> dict | None:
    """Latest decided gate for exactly this model artifact, with how often it was run and failed."""
    if not model_pin:
        return None
    wanted = {key: str(model_pin.get(key)) for key in ("name", "version", "artifact_sha256")}
    rows = db.execute(select(DmrvSnapshot).where(DmrvSnapshot.project_id == project_id, DmrvSnapshot.kind == KIND)
                      .order_by(DmrvSnapshot.created_at, DmrvSnapshot.id)).scalars()
    decided = [row for row in rows
               if row.inputs.get("model") == wanted and row.outputs["result"]["status"] in {"passed", "failed"}]
    if not decided:
        return None
    latest = decided[-1]
    return {
        "status": latest.outputs["result"]["status"], "validation_design": latest.inputs["validation_design"],
        "snapshot_hash": latest.snapshot_hash, "runs": len(decided),
        "failures": sum(row.outputs["result"]["status"] == "failed" for row in decided),
    }
