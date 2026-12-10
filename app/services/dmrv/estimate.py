"""Stratified estimate of carbon stock from a project's measured plots, frozen as an immutable snapshot.

Reads plots, visits and trees already in the database, builds per-plot carbon
density for one monitoring period, and hands the numbers to ``estimator``. The
result is a content-addressed ``stratified_estimate`` snapshot: the same inputs
return the same snapshot, a different input creates a new one. Nothing is
defaulted silently: the carbon fraction, when not supplied, is the module
placeholder and the output says so.
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models.dmrv_boundary import BoundaryVersion
from app.db.models.dmrv_field import SurveyPlot, SurveyVisit, TreeMeasurement
from app.db.models.dmrv_job import DmrvSnapshot
from app.db.models.dmrv_monitoring import DmrvMonitoringPeriod
from app.schemas.dmrv_estimate import StratifiedEstimateRequest
from app.services.dmrv import allometry_library, coordinate_qa, estimator, snapshots, wood_density
from app.services.dmrv.allometry import AllometricModel, AllometryError
from app.services.dmrv.authz import Principal, authorize
from app.services.dmrv.errors import DmrvError
from app.services.dmrv.field_data import LIVE_STATUSES
from app.services.dmrv.field_metrics import DEFAULT_CARBON_FRACTION, plot_density

KIND = "stratified_estimate"


class _Density:
    """Wood density per species for one request, remembering how each was resolved."""

    def __init__(self, config) -> None:
        self.config = config
        self.used: dict[str, dict] = {}
        self.overrides = {" ".join(k.split()).casefold(): v for k, v in config.overrides.items()}

    def __call__(self, species: str | None) -> float | None:
        name = " ".join((species or "").split())
        found = self.used.get(name)
        if found is None:
            override = self.overrides.get(name.casefold())
            if override is not None:
                found = {"value": override.value, "level": "override", "source": override.source}
            elif self.config.use_gwdd_2009:
                found = wood_density.lookup(name, region=self.config.region, allow_genus_mean=self.config.allow_genus_mean)
            if found is None:
                return None
            self.used[name] = found
        return found["value"]

    def as_dict(self) -> dict:
        return {
            "dataset": wood_density.DATASET if self.config.use_gwdd_2009 else None,
            "dataset_doi": wood_density.DOI if self.config.use_gwdd_2009 else None,
            "dataset_sha256": wood_density.SHA256 if self.config.use_gwdd_2009 else None,
            "region": self.config.region, "allow_genus_mean": self.config.allow_genus_mean,
            "species": {k: self.used[k] for k in sorted(self.used)},
        }


def _plot_value(db: Session, plot: SurveyPlot, period: DmrvMonitoringPeriod, request: StratifiedEstimateRequest,
                model: AllometricModel | None, carbon_fraction: Decimal,
                density_of: _Density | None = None) -> tuple[dict | None, list[str]]:
    """Carbon density of the plot's latest visit inside the period, or the reasons it cannot be used."""
    visit = db.execute(
        select(SurveyVisit).where(
            SurveyVisit.plot_id == plot.id, SurveyVisit.visit_date >= period.start_date, SurveyVisit.visit_date <= period.end_date
        ).order_by(SurveyVisit.visit_date.desc()).limit(1)
    ).scalar_one_or_none()
    if visit is None:
        return None, ["no_visit_in_period"]
    trees = db.execute(select(TreeMeasurement).where(TreeMeasurement.visit_id == visit.id)).scalars().all()
    living = [t for t in trees if t.status in LIVE_STATUSES]
    reasons: list[str] = []
    if model is None:
        biomass = [t.biomass_kg for t in living]
    else:
        biomass = []
        failed: dict[str, int] = {}
        for t in living:
            try:
                if model.requires_wood_density:
                    if density_of is None:
                        return None, ["wood_density_configuration_missing"]
                    rho = density_of(t.species)
                else:
                    rho = None
                biomass.append(model.biomass_kg(t.dbh_cm, t.height_m, rho))
            except AllometryError as exc:
                failed[exc.code] = failed.get(exc.code, 0) + 1
        reasons.extend(f"allometry:{code}:{count}_trees" for code, count in sorted(failed.items()))
        if reasons:  # a plot with a tree the equation cannot size is excluded whole; never summed over the rest
            return None, reasons
    density = plot_density(biomass, plot.area_m2, plot.area_basis, carbon_fraction=carbon_fraction)
    reasons.extend(density.blockers)
    area_m2 = density.area_m2
    carbon_mg_c_per_ha = density.carbon_mg_c_per_ha
    if reasons or area_m2 is None or carbon_mg_c_per_ha is None:
        return None, sorted(set(reasons)) or ["density_unavailable"]
    return {
        "plot_code": plot.plot_code, "visit_date": visit.visit_date.isoformat(), "tree_count": len(trees),
        "living_trees": len(living), "area_m2": float(area_m2), "area_basis": density.area_basis,
        "carbon_mg_c_per_ha": float(carbon_mg_c_per_ha),
    }, []


def evaluate(db: Session, project_id: str, request: StratifiedEstimateRequest) -> tuple[dict, dict]:
    period = db.execute(select(DmrvMonitoringPeriod).where(
        DmrvMonitoringPeriod.id == request.monitoring_period_id, DmrvMonitoringPeriod.project_id == project_id)).scalar_one_or_none()
    if period is None:
        raise DmrvError(404, "not_found", "Periode monitoring tidak ditemukan.")
    if period.status == "planned":
        raise DmrvError(409, "monitoring_period_not_started", "Mulai periode monitoring sebelum membuat estimasi.")
    boundary = db.get(BoundaryVersion, period.boundary_version_id)
    model = None
    if request.biomass_source == "allometric":
        try:
            if request.allometric_model_id:
                model = allometry_library.get(request.allometric_model_id)
            elif request.allometric_model is None:
                raise DmrvError(422, "allometric_model_missing", "Pilih persamaan allometri yang terdaftar.")
            else:
                model = AllometricModel.create(**request.allometric_model.model_dump())
        except AllometryError as exc:
            raise DmrvError(422, f"allometry_{exc.code}", str(exc)) from None
    needs_density = model is not None and model.requires_wood_density
    if needs_density != (request.wood_density is not None):
        raise DmrvError(422, "wood_density_config_mismatch",
                        "wood_density wajib untuk persamaan berbasis kerapatan kayu, dan hanya untuk itu.")
    density_of = _Density(request.wood_density) if needs_density else None
    carbon_fraction = Decimal(str(request.carbon_fraction)) if request.carbon_fraction is not None else DEFAULT_CARBON_FRACTION
    codes = [c for s in request.strata for c in s.plot_codes]
    plots = {p.plot_code: p for p in db.execute(
        select(SurveyPlot).where(SurveyPlot.project_id == project_id, SurveyPlot.plot_code.in_(codes))).scalars()}

    samples, used, excluded, blockers = [], [], [], []
    for stratum in request.strata:
        values = []
        for code in stratum.plot_codes:
            plot = plots.get(code)
            if plot is None:
                blockers.append(f"plot_not_found:{code}")
                continue
            value, reasons = _plot_value(db, plot, period, request, model, carbon_fraction, density_of)
            if value is None:
                excluded.append({"plot_code": code, "stratum": stratum.key, "reasons": reasons})
            else:
                values.append(value["carbon_mg_c_per_ha"])
                used.append({**value, "stratum": stratum.key})
        samples.append(estimator.StratumSample(stratum.key, stratum.area_ha, tuple(values)))

    strata_area = sum(s.area_ha for s in request.strata)
    area_check = {
        "strata_area_ha": strata_area, "boundary_area_ha": boundary.area_ha if boundary else None,
        "tolerance": request.area_tolerance,
    }
    if boundary is None or abs(strata_area - boundary.area_ha) > request.area_tolerance * boundary.area_ha:
        blockers.append("strata_area_mismatch")
    all_issues, _ = coordinate_qa.project_issues(db, project_id, boundary, tolerance_m=request.coordinate_tolerance_m)
    requested = set(codes)
    coordinate_issues = [i for i in all_issues if i["plot_code"] in requested]
    excused = {(e.plot_code, e.code) for e in request.coordinate_exceptions}
    blockers.extend(f"coordinate_qa:{i['code']}:{i['plot_code']}" for i in coordinate_issues
                    if i["severity"] == "error" and (i["plot_code"], i["code"]) not in excused)
    result = estimator.stratified_estimate(samples, request.confidence_level)
    if blockers:
        result = {"status": "blocked", "blockers": sorted(set(blockers + result.get("blockers", [])))}
    inputs = {
        "algorithm": estimator.ALGORITHM,
        "request": request.model_dump(mode="json"),
        "period": {"id": period.id, "start_date": period.start_date.isoformat(), "end_date": period.end_date.isoformat()},
        "boundary": {"version": boundary.version, "checksum": boundary.checksum, "area_ha": boundary.area_ha} if boundary else None,
        "carbon_fraction": float(carbon_fraction),
        "carbon_fraction_is_placeholder": request.carbon_fraction is None,
        "allometric_model": model.as_dict() if model else None,
        "wood_density": density_of.as_dict() if density_of else None,
        "area_check": area_check,
        "coordinate_qa": {
            "tolerance_m": request.coordinate_tolerance_m, "issues": coordinate_issues,
            "exceptions": [e.model_dump() for e in request.coordinate_exceptions],
        },
        "plots_used": sorted(used, key=lambda r: (r["stratum"], r["plot_code"])),
    }
    outputs = {"result": result, "excluded_plots": sorted(excluded, key=lambda r: (r["stratum"], r["plot_code"]))}
    return inputs, outputs


def estimate(db: Session, *, project_id: str, principal: Principal, request: StratifiedEstimateRequest,
             request_id: str | None) -> tuple[DmrvSnapshot, bool]:
    authorize(db, project_id, principal, "field.summary.run")
    inputs, outputs = evaluate(db, project_id, request)
    result = outputs["result"]
    return snapshots.freeze(
        db, project_id=project_id, principal=principal, kind=KIND, inputs=inputs, outputs=outputs,
        action="estimate.stratified.create", request_id=request_id,
        audit_after={"status": result["status"], "n_plots": result.get("n_plots"),
                     "excluded_plots": len(outputs["excluded_plots"])},
    )
