"""Equations of Verra VM0047 v1.1 (14 May 2025), area-based approach. Pure functions.

Source: https://verra.org/wp-content/uploads/2025/05/VM0047-v1.1_Final.pdf
Equation numbers below are the methodology's own. Where its text leaves a choice
open, the choice made here is marked ``INTERPRETATION`` and has to be confirmed by
a carbon expert and the VVB. Computing these equations does not make a project
conform to VM0047: applicability, additionality, donor-pool rules, VMD0054 leakage,
the non-permanence buffer and validation/verification are outside this module.
"""
from __future__ import annotations

import math

from app.services.dmrv.estimator import _t_cdf

VERSION = "VM0047 v1.1"
ALGORITHM = "vm0047_v1.1_area_based_v1"
SOURCE_URL = "https://verra.org/wp-content/uploads/2025/05/VM0047-v1.1_Final.pdf"
CARBON_FRACTION = 0.47  # parameter table CF, citing the 2006 IPCC Guidelines
CO2_PER_C = 44.0 / 12.0  # Eq. (1)
SDM_LIMIT = 0.25  # A1.4 step 3
MIN_PROJECT_PLOTS = 30  # A1.4 steps 1 and 5
Z_CRITICAL = 1.96  # Eq. (A7)
CONTROL_SLOPE_ALPHA = 0.05  # A1.4 step 6
UNCERTAINTY_CONFIDENCE = 0.90  # two-tailed, alpha = 0.1, Eq. (28)
UNCERTAINTY_ALLOWANCE = 0.10  # Eq. (28)


class Vm0047Error(ValueError):
    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


def control_weights(distances: list[float]) -> list[float]:
    """Eq. (A1): w_j = exp(-MD_j) / sum exp(-MD_j).

    The prose says "inverse of the distance"; the printed equation is exponential. The equation is followed.
    """
    if not distances or not all(math.isfinite(d) and d >= 0 for d in distances):
        raise Vm0047Error("distance_invalid")
    base = min(distances)  # shifting every distance by a constant leaves the ratio unchanged, and avoids underflow
    raw = [math.exp(-(d - base)) for d in distances]
    total = math.fsum(raw)
    return [r / total for r in raw]


def standardized_difference_of_means(project: list[float], control_sets: list[list[tuple[float, float]]]) -> float:
    """Eq. (A2) for one covariate. ``control_sets[i]`` is [(weight, value), ...] for project plot i.

    INTERPRETATION: the control variance is the reliability-weighted sample variance over all matched controls.
    """
    n = len(project)
    if n < 2 or len(control_sets) != n:
        raise Vm0047Error("sdm_input_invalid")
    mean_p = math.fsum(project) / n
    var_p = math.fsum((v - mean_p) ** 2 for v in project) / (n - 1)
    mean_c = math.fsum(math.fsum(w * v for w, v in group) for group in control_sets) / n
    pairs = [pair for group in control_sets for pair in group]
    v1 = math.fsum(w for w, _ in pairs)
    v2 = math.fsum(w * w for w, _ in pairs)
    centre = math.fsum(w * v for w, v in pairs) / v1
    var_c = math.fsum(w * (v - centre) ** 2 for w, v in pairs) / (v1 - v2 / v1)
    pooled = (var_p + var_c) / 2.0
    if pooled <= 0:
        return 0.0 if math.isclose(mean_p, mean_c) else math.inf
    return abs(mean_p - mean_c) / math.sqrt(pooled)


def weighted_slope(points: list[tuple[float, float, float]]) -> dict:
    """Eq. (A5)/(A6): slope of the weighted least squares line through (weight, t, SI).

    VM0047 asks for a standard error and a p-value of this slope without defining them.
    INTERPRETATION: weights are scaled to average 1 and the usual residual-based error with n-2 degrees of
    freedom is used. Repeated observations of one plot are not independent, so this error may be too small.
    """
    n = len(points)
    sw = math.fsum(w for w, _, _ in points)
    if n < 2 or sw <= 0:
        raise Vm0047Error("slope_needs_observations")
    t_bar = math.fsum(w * t for w, t, _ in points) / sw
    y_bar = math.fsum(w * y for w, _, y in points) / sw
    sxx = math.fsum(w * (t - t_bar) ** 2 for w, t, _ in points)
    if sxx <= 0:
        raise Vm0047Error("slope_needs_two_times")
    slope = math.fsum(w * (t - t_bar) * (y - y_bar) for w, t, y in points) / sxx
    se = p_value = None
    if n > 2:
        sse = math.fsum(w * (y - y_bar - slope * (t - t_bar)) ** 2 for w, t, y in points)
        se = math.sqrt((sse * n / sw) / (n - 2) / (sxx * n / sw))
        if se > 0:
            p_value = 2.0 * (1.0 - _t_cdf(abs(slope / se), n - 2))
        else:
            p_value = 0.0 if slope else 1.0
    return {"slope": slope, "se": se, "p_value": p_value, "n_observations": n}


def z_statistic(project_slope: float, control_slope: float, se_project: float, se_control: float) -> float:
    """Eq. (A7)."""
    pooled = se_project ** 2 + se_control ** 2
    if pooled <= 0:
        raise Vm0047Error("slope_se_zero", "Galat baku kedua slope nol; uji Z tidak terdefinisi.")
    return (project_slope - control_slope) / math.sqrt(pooled)


def performance_benchmark(project_slope: float, control_slope: float, se_project: float, se_control: float,
                          p_control: float) -> dict:
    """A1.4 step 6 and Eq. (A8). PB = 1 (nothing creditable) when the two slopes do not differ significantly."""
    z = z_statistic(project_slope, control_slope, se_project, se_control)
    if abs(z) < Z_CRITICAL:
        return {"z": z, "significantly_different": False, "control_slope_applied": None, "pb": 1.0}
    applied = 0.0 if (p_control > CONTROL_SLOPE_ALPHA or control_slope < 0) else control_slope
    if project_slope <= 0:
        raise Vm0047Error("project_slope_not_positive",
                          "Slope SI proyek tidak positif; VM0047 tidak mendefinisikan PB untuk keadaan ini.")
    return {"z": z, "significantly_different": True, "control_slope_applied": applied, "pb": applied / project_slope}


def uncertainty_deduction(se_change: float, change: float, t_value: float) -> float:
    """Eq. (28)/(A16) as a fraction: min(1, max(0, T * SE / dC - 0.10)).

    For a change that is not positive the ratio has no meaning; no deduction is applied so that a loss counts in full.
    """
    if change <= 0:
        return 0.0
    return min(1.0, max(0.0, t_value * se_change / change - UNCERTAINTY_ALLOWANCE))


def standard_error_of_change(se_t0: float, se_t: float, rho: float) -> float:
    """Numerator of Eq. (28); rho = 0 for independent inventories."""
    return math.sqrt(max(0.0, se_t0 ** 2 + se_t ** 2 - 2.0 * rho * se_t0 * se_t))


def cumulative_term(delta_c: float, pb: float, unc: float, project_emissions: float, leakage: float) -> float:
    """One bracket of Eq. (32), all quantities in t CO2e, PB and UNC as fractions."""
    return min(delta_c, delta_c * (1.0 - pb)) * (1.0 - unc) - project_emissions - leakage


def removals(current: float, previous: float, interval_years: float) -> dict:
    """Eq. (32) and (34)."""
    if interval_years <= 0:
        raise Vm0047Error("interval_invalid")
    total = current - previous
    return {"cr_t_co2e": total, "cr_annualized_t_co2e_per_year": total / interval_years}
