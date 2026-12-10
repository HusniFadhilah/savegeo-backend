"""Stratified estimate of carbon density and stock from measured plots (area-based sampling).

Pure statistics, no database. For strata h with area A_h, n_h plots and plot
densities y_hi (Mg C/ha):

    W_h = A_h / A            mean = sum_h W_h * ybar_h
    Var(mean) = sum_h W_h**2 * s_h**2 / n_h        (finite population correction ignored)
    df (Satterthwaite) = Var**2 / sum_h (W_h**2 * s_h**2 / n_h)**2 / (n_h - 1)
    interval = mean +/- t(df, confidence) * sqrt(Var)

It never fills a gap: a stratum with fewer than two plots has no variance and
blocks the whole estimate. It applies no conservative deduction, buffer or
baseline; those are methodology decisions made elsewhere.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist

ALGORITHM = "stratified_mean_satterthwaite_v1"
MIN_PLOTS_PER_STRATUM = 2


@dataclass(frozen=True)
class StratumSample:
    key: str
    area_ha: float
    values: tuple[float, ...]  # plot densities, Mg C/ha


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularized incomplete beta (Lentz's method)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _t_cdf(t: float, df: float) -> float:
    x = df / (df + t * t)
    tail = 0.5 * _betainc(df / 2.0, 0.5, x)
    return 1.0 - tail if t > 0 else tail


def t_quantile(p: float, df: float) -> float:
    """Student t quantile for 0.5 < p < 1 (bisection on the exact CDF; normal beyond df 1e6)."""
    if not 0.5 < p < 1.0:
        raise ValueError("p must be in (0.5, 1)")
    if df <= 0:
        raise ValueError("df must be positive")
    if df > 1e6:
        return NormalDist().inv_cdf(p)
    lo, hi = 0.0, 1.0
    while _t_cdf(hi, df) < p:
        hi *= 2.0
        if hi > 1e12:
            raise ValueError("quantile did not converge")
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if _t_cdf(mid, df) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def stratified_estimate(strata: list[StratumSample], confidence_level: float) -> dict:
    """Return ``{"status": "estimated", ...}`` or ``{"status": "blocked", "blockers": [...]}``."""
    if not 0.5 < confidence_level < 1.0:
        raise ValueError("confidence_level must be in (0.5, 1)")
    blockers: list[str] = []
    if not strata:
        blockers.append("no_strata")
    for s in strata:
        if not (s.area_ha > 0 and math.isfinite(s.area_ha)):
            blockers.append(f"stratum_area_invalid:{s.key}")
        if len(s.values) < MIN_PLOTS_PER_STRATUM:
            blockers.append(f"stratum_plots_below_minimum:{s.key}:{len(s.values)}<{MIN_PLOTS_PER_STRATUM}")
        elif not all(math.isfinite(v) and v >= 0 for v in s.values):
            blockers.append(f"stratum_value_invalid:{s.key}")
    if blockers:
        return {"status": "blocked", "blockers": blockers}

    total_area = sum(s.area_ha for s in strata)
    rows, mean, var, denom = [], 0.0, 0.0, 0.0
    for s in strata:
        n = len(s.values)
        ybar = math.fsum(s.values) / n
        s2 = math.fsum((v - ybar) ** 2 for v in s.values) / (n - 1)
        w = s.area_ha / total_area
        term = w * w * s2 / n
        mean += w * ybar
        var += term
        denom += term * term / (n - 1)
        rows.append({
            "key": s.key, "area_ha": s.area_ha, "weight": w, "n_plots": n, "mean_mg_c_per_ha": ybar,
            "sd_mg_c_per_ha": math.sqrt(s2), "se_mg_c_per_ha": math.sqrt(s2 / n),
            "stock_mg_c": s.area_ha * ybar,
        })
    se = math.sqrt(var)
    warnings: list[str] = []
    if var == 0.0:
        df = None
        half = 0.0
        warnings.append("zero_variance_all_strata")  # identical plots: an interval of zero width is not evidence of precision
    else:
        df = var * var / denom
        half = t_quantile(0.5 + confidence_level / 2.0, df) * se
    return {
        "status": "estimated",
        "algorithm": ALGORITHM,
        "confidence_level": confidence_level,
        "total_area_ha": total_area,
        "n_plots": sum(r["n_plots"] for r in rows),
        "strata": rows,
        "mean_mg_c_per_ha": mean,
        "se_mg_c_per_ha": se,
        "df": df,
        "interval_mg_c_per_ha": {"lower": mean - half, "upper": mean + half, "half_width": half},
        "relative_half_width_pct": (100.0 * half / mean) if mean > 0 else None,
        "stock_mg_c": total_area * mean,
        "stock_interval_mg_c": {"lower": total_area * (mean - half), "upper": total_area * (mean + half)},
        "warnings": warnings,
        "qualification": (
            "Estimasi statistik dari plot yang terukur untuk satu periode. Tidak memuat baseline, pengurangan "
            "konservatif, buffer, kebocoran, atau penyesuaian lain; bukan klaim kredit karbon."
        ),
    }
