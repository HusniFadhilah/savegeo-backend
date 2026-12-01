"""Parse and normalize interval-level soil organic carbon CSV sources."""

from __future__ import annotations

import csv
import hashlib
import io
import math
import re
from collections import OrderedDict
from typing import Any, Literal, overload


class SOCImportError(ValueError):
    """A source CSV cannot be safely interpreted as SOC interval data."""


_COLUMN_ALIASES = {
    "site_id": ("site_id_guess", "site_id", "site", "lokasi"),
    "sample_code": ("sample_code", "transect_id", "plot_id", "kode_sampel", "sampel"),
    "depth_start_cm": ("depth_start_cm", "start_depth_cm", "kedalaman_awal_cm"),
    "depth_end_cm": ("depth_end_cm", "end_depth_cm", "kedalaman_akhir_cm"),
    "thickness_cm": ("thickness_cm", "interval_thickness_cm", "tebal_cm"),
    "bulk_density_g_cm3": ("bulk_density_g_cm3", "bulk_density", "bd_g_cm3", "bobot_isi_g_cm3"),
    "organic_carbon_pct": (
        "organic_carbon_pct", "organic_c_pct", "c_organic_pct", "c_organik_pct"
    ),
    "ct_g_cm2_reported": ("ct_g_cm2_reported", "ct_reported_g_cm2"),
    "soc_stock_tC_ha_reported": (
        "soc_stock_tc_ha_reported", "soc_stock_ton_c_ha_reported", "soc_reported_t_c_ha"
    ),
    "source_row_reference": ("source_pdf_line", "source_row_number", "source_line", "source_page"),
}


def _header_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lstrip("\ufeff").lower()).strip("_")


@overload
def _number(
    value: str | None, *, field: str, row_number: int, required: Literal[True] = True
) -> float: ...


@overload
def _number(
    value: str | None, *, field: str, row_number: int, required: Literal[False]
) -> float | None: ...


@overload
def _number(value: str | None, *, field: str, row_number: int, required: bool) -> float | None: ...


def _number(value: str | None, *, field: str, row_number: int, required: bool = True) -> float | None:
    if value is None or not value.strip():
        if required:
            raise SOCImportError(f"Row {row_number}: {field} is required")
        return None
    try:
        parsed = float(value.strip().replace(" ", ""))
    except ValueError as exc:
        raise SOCImportError(f"Row {row_number}: {field} must be numeric") from exc
    if not math.isfinite(parsed):
        raise SOCImportError(f"Row {row_number}: {field} must be finite")
    return parsed


def parse_soc_csv(content: bytes) -> dict[str, Any]:
    """Return validated interval rows and an exact-profile deduplication audit.

    Reported source fields are preserved. Ct and SOC stock are independently
    recalculated from bulk density, organic carbon, and interval thickness.
    Exact duplicate profiles are dropped after the first complete profile and
    recorded in ``duplicate_samples_removed``.
    """
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SOCImportError("CSV must be UTF-8 or UTF-8 with BOM") from exc
    if not text.strip():
        raise SOCImportError("CSV is empty")

    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text, newline=""), dialect=dialect)
    if not reader.fieldnames:
        raise SOCImportError("CSV header row is missing")

    normalized_headers = {_header_key(name): name for name in reader.fieldnames if name}
    resolved: dict[str, str] = {}
    for field, aliases in _COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in normalized_headers:
                resolved[field] = normalized_headers[alias]
                break
    required_fields = {
        "site_id", "sample_code", "depth_start_cm", "depth_end_cm",
        "bulk_density_g_cm3", "organic_carbon_pct",
    }
    missing = sorted(required_fields - set(resolved))
    if missing:
        raise SOCImportError(f"CSV is missing required SOC columns: {', '.join(missing)}")

    grouped: OrderedDict[tuple[str, str], list[dict[str, Any]]] = OrderedDict()
    identities: set[tuple[str, str, float, float]] = set()
    for row_number, raw_row in enumerate(reader, start=2):
        if not any(value and value.strip() for value in raw_row.values() if isinstance(value, str)):
            continue
        raw = {str(key or "").strip(): (value or "").strip() for key, value in raw_row.items()}
        site_id = str(raw_row.get(resolved["site_id"]) or "").strip()
        sample_code = str(raw_row.get(resolved["sample_code"]) or "").strip()
        if not site_id or not sample_code:
            raise SOCImportError(f"Row {row_number}: site_id and sample_code are required")

        start = _number(raw_row.get(resolved["depth_start_cm"]), field="depth_start_cm", row_number=row_number)
        end = _number(raw_row.get(resolved["depth_end_cm"]), field="depth_end_cm", row_number=row_number)
        thickness_value = (
            _number(raw_row.get(resolved["thickness_cm"]), field="thickness_cm", row_number=row_number, required=False)
            if "thickness_cm" in resolved else None
        )
        thickness = end - start
        if start < 0 or thickness <= 0:
            raise SOCImportError(f"Row {row_number}: depth interval must have start >= 0 and end > start")
        if thickness_value is not None and not math.isclose(thickness_value, thickness, abs_tol=0.01):
            raise SOCImportError(f"Row {row_number}: thickness_cm does not match depth boundaries")

        density = _number(raw_row.get(resolved["bulk_density_g_cm3"]), field="bulk_density_g_cm3", row_number=row_number)
        organic_carbon = _number(raw_row.get(resolved["organic_carbon_pct"]), field="organic_carbon_pct", row_number=row_number)
        if density <= 0:
            raise SOCImportError(f"Row {row_number}: bulk density must be greater than zero")
        if organic_carbon < 0 or organic_carbon > 100:
            raise SOCImportError(f"Row {row_number}: organic carbon must be between 0 and 100 percent")

        site_key, sample_key = site_id.casefold(), sample_code.casefold()
        interval_key = (site_key, sample_key, start, end)
        if interval_key in identities:
            raise SOCImportError(
                f"Row {row_number}: duplicate depth interval for {site_id}/{sample_code}"
            )
        identities.add(interval_key)

        ct_calculated = density * organic_carbon / 100 * thickness
        stock_calculated = ct_calculated * 100
        item = {
            "site_id": site_id,
            "sample_code": sample_code,
            "depth_start_cm": start,
            "depth_end_cm": end,
            "thickness_cm": thickness,
            "bulk_density_g_cm3": density,
            "organic_carbon_pct": organic_carbon,
            "ct_g_cm2_reported": _number(
                raw_row.get(resolved["ct_g_cm2_reported"]), field="ct_g_cm2_reported", row_number=row_number, required=False
            ) if "ct_g_cm2_reported" in resolved else None,
            "ct_g_cm2_calculated": ct_calculated,
            "soc_stock_tC_ha_reported": _number(
                raw_row.get(resolved["soc_stock_tC_ha_reported"]),
                field="soc_stock_tC_ha_reported", row_number=row_number, required=False,
            ) if "soc_stock_tC_ha_reported" in resolved else None,
            "soc_stock_tC_ha_calculated": stock_calculated,
            "source_row_reference": (
                str(raw_row.get(resolved["source_row_reference"]) or "").strip()
                if "source_row_reference" in resolved else None
            ),
            "source_row_number": row_number,
            "raw": raw,
        }
        grouped.setdefault((site_key, sample_key), []).append(item)

    if not grouped:
        raise SOCImportError("CSV contains no SOC interval rows")

    kept: list[dict[str, Any]] = []
    duplicate_samples_removed: list[dict[str, Any]] = []
    retained_profiles: dict[tuple[str, tuple[tuple[float, float, float, float], ...]], tuple[str, str]] = {}
    for group_key, rows in grouped.items():
        site_key, _sample_key = group_key
        ordered_rows = sorted(rows, key=lambda item: (item["depth_start_cm"], item["depth_end_cm"]))
        profile = tuple(
            (r["depth_start_cm"], r["depth_end_cm"], round(r["bulk_density_g_cm3"], 8), round(r["organic_carbon_pct"], 8))
            for r in ordered_rows
        )
        complete_profile = (
            len(ordered_rows) >= 2
            and math.isclose(ordered_rows[0]["depth_start_cm"], 0.0, abs_tol=0.01)
            and ordered_rows[-1]["depth_end_cm"] >= 20
            and all(
                math.isclose(current["depth_end_cm"], following["depth_start_cm"], abs_tol=0.01)
                for current, following in zip(ordered_rows, ordered_rows[1:])
            )
        )
        # Compare only contiguous profiles starting at the surface. A partial
        # overlap is not sufficient evidence that two distinct samples match.
        profile_key = (site_key, profile)
        if complete_profile and profile_key in retained_profiles:
            retained_site, retained_sample = retained_profiles[profile_key]
            duplicate_samples_removed.append({
                "site_id": rows[0]["site_id"],
                "sample_code": rows[0]["sample_code"],
                "duplicate_of": f"{retained_site}/{retained_sample}",
                "interval_rows_removed": len(rows),
                "source_row_numbers": [r["source_row_number"] for r in rows],
                "reason": "all depth boundaries, bulk density, and organic-carbon values match the earlier profile",
            })
            continue
        if complete_profile:
            retained_profiles[profile_key] = (rows[0]["site_id"], rows[0]["sample_code"])
        kept.extend(rows)

    return {
        "rows": kept,
        "duplicate_samples_removed": duplicate_samples_removed,
        "source_interval_rows": sum(len(rows) for rows in grouped.values()),
        "imported_interval_rows": len(kept),
        "sample_groups": len({(r["site_id"].casefold(), r["sample_code"].casefold()) for r in kept}),
        "source_sha256": hashlib.sha256(content).hexdigest(),
    }
