"""Build the multi-plot Bu Dessy validation CSV for ``evaluate_c13_field_validation``.

The partner workbook package contains tree rows (``Data_Pohon_Lengkap.csv``), corrected
coordinates (``Koordinat_Lengkap_Dikoreksi.csv``) and the notebook's plot table
(``plot_level_dataset.csv``, which carries the survey year and location label). The field
data stays outside the repository; this script only reshapes it.

Selection rules, applied in this order and recorded in the summary file:

1. Plots without corrected coordinates are excluded (the model cannot be sampled).
2. Tree rows without a dry biomass value are dropped and counted per plot.
3. Plots that share one coordinate are treated as one location:
   * different location labels on one coordinate mean a coordinate entry error, so the
     whole group is excluded;
   * the same location measured in different years keeps only the measurement closest to
     the model year, so one place is never counted twice;
   * the same location measured more than once in that closest year is ambiguous and the
     whole group is excluded.

Every kept plot uses the 20 x 20 m (400 m2) transect plot of the survey protocol.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from collections import defaultdict
from pathlib import Path

PLOT_AREA_M2 = 400
MODEL_YEAR = 2023
FIELDS = ["Point ID", "Lokasi", "Transek", "Tahun", "Latitude", "Longitude", "Luas Plot (m2)", "Biomassa (kg)"]


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def _number(value: str | None) -> float | None:
    try:
        number = float(value) if value not in (None, "") else None
    except ValueError:
        return None
    return number if number is not None and math.isfinite(number) else None


def build(package: Path) -> tuple[list[dict[str, object]], dict[str, object]]:
    trees = _read(package / "Data_Pohon_Lengkap.csv")
    coordinates = {row["Point ID"]: row for row in _read(package / "Koordinat_Lengkap_Dikoreksi.csv")}
    plots = {row["Point ID"]: row for row in _read(package / "outputs_notebook" / "plot_level_dataset.csv")}

    excluded: dict[str, str] = {}
    for point in sorted(plots, key=int):
        if point not in coordinates:
            excluded[point] = "no corrected coordinate"

    groups: dict[tuple[float, float], list[str]] = defaultdict(list)
    for point in plots:
        if point in excluded:
            continue
        row = coordinates[point]
        groups[(round(float(row["Latitude"]), 7), round(float(row["Longitude"]), 7))].append(point)

    kept: list[str] = []
    for members in groups.values():
        if len(members) == 1:
            kept.append(members[0])
            continue
        labels = {plots[p]["location"].strip().lower() for p in members}
        if len(labels) > 1:
            for p in members:
                excluded[p] = "coordinate shared by different locations " + ", ".join(sorted(members, key=int))
            continue
        distance = min(abs(int(plots[p]["year"]) - MODEL_YEAR) for p in members)
        closest = [p for p in members if abs(int(plots[p]["year"]) - MODEL_YEAR) == distance]
        if len(closest) > 1:
            for p in members:
                excluded[p] = "same location measured twice in one year " + ", ".join(sorted(members, key=int))
            continue
        kept.append(closest[0])
        for p in members:
            if p != closest[0]:
                excluded[p] = f"repeat measurement of plot {closest[0]} (kept the year closest to {MODEL_YEAR})"

    missing_biomass: dict[str, int] = defaultdict(int)
    rows: list[dict[str, object]] = []
    kept_set = set(kept)
    for tree in trees:
        point = tree["Point ID"]
        if point not in kept_set:
            continue
        biomass = _number(tree.get("Biomassa (kg)"))
        if biomass is None:
            missing_biomass[point] += 1
            continue
        coordinate, plot = coordinates[point], plots[point]
        rows.append({
            "Point ID": point, "Lokasi": plot["location"], "Transek": plot["transect"], "Tahun": int(plot["year"]),
            "Latitude": float(coordinate["Latitude"]), "Longitude": float(coordinate["Longitude"]),
            "Luas Plot (m2)": PLOT_AREA_M2, "Biomassa (kg)": biomass,
        })
    with_trees = {str(row["Point ID"]) for row in rows}
    for point in kept:
        if point not in with_trees:
            excluded[point] = "no tree row with dry biomass"
    summary = {
        "plots_in_package": len(plots),
        "plots_kept": len(with_trees),
        "locations_kept": len({plots[p]["location"].strip().lower() for p in with_trees}),
        "years_kept": dict(sorted({y: sum(int(plots[p]["year"]) == y for p in with_trees)
                                   for y in {int(plots[p]["year"]) for p in with_trees}}.items())),
        "plot_area_m2": PLOT_AREA_M2,
        "tree_rows_kept": len(rows),
        "tree_rows_without_biomass_dropped": dict(sorted(missing_biomass.items(), key=lambda item: int(item[0]))),
        "excluded": dict(sorted(excluded.items(), key=lambda item: int(item[0]))),
    }
    return rows, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("package", type=Path, help="Paket_Notebook_Estimasi_Stok_Karbon_Full folder")
    parser.add_argument("--output", type=Path, required=True, help="CSV to write (keep it outside the repository)")
    args = parser.parse_args()
    rows, summary = build(args.package)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    args.output.with_suffix(".summary.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("plots_in_package", "plots_kept", "locations_kept", "years_kept")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
