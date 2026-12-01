"""Prepare auditable PT Dahana transect geometries and tree rows from the survey report."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path

from docx import Document
from pyproj import Transformer


COORDINATE_RE = re.compile(
    r"(?<!\d)(\d{3}\.\d{3},\d{3})\s+(9\.\d{3}\.\d{3},\d{3})(?!\d)"
)
TREE_HEADERS = {
    "tree_id": ("no.", "no"),
    "species": ("jenis pohon",),
    "circumference_cm": ("keliling (cm)",),
    "dbh_cm": ("diameter (cm)",),
    "agb_kg": ("agb (kg)",),
    "bgb_kg": ("bgb (kg)",),
}


def localized_number(value: str) -> float:
    value = value.strip().replace(".", "").replace(",", ".")
    return float(value)


def parse_utm_pair(easting: str, northing: str) -> list[float]:
    return [localized_number(easting), localized_number(northing)]


def unique_coordinates(table) -> list[list[float]]:
    points: list[list[float]] = []
    for row in table.rows:
        for cell in row.cells:
            for match in COORDINATE_RE.finditer(cell.text.replace("\n", " ")):
                point = parse_utm_pair(*match.groups())
                if point not in points:
                    points.append(point)
    return points


def table_plot_id(table) -> str | None:
    text = " ".join(cell.text for row in table.rows[:2] for cell in row.cells)
    match = re.search(r"No\.\s*Transek:\s*T(\d+)\b", text, re.IGNORECASE)
    return f"T{int(match.group(1))}" if match else None


def find_plot_polygons(document) -> dict[str, list[list[float]]]:
    polygons: dict[str, list[list[float]]] = {}
    for index, table in enumerate(document.tables):
        plot_id = table_plot_id(table)
        points = unique_coordinates(table)
        # T4's heading was split into a separate one-cell table on the prior page.
        if index == 8 and plot_id is None and len(points) == 4:
            plot_id = "T4"
        if plot_id and len(points) == 4:
            polygons[plot_id] = points
    if set(polygons) != {f"T{i}" for i in range(1, 11)}:
        raise ValueError(f"Expected 10 four-corner transects; found {sorted(polygons)}")
    return polygons


def normalized_header(value: str) -> str:
    return " ".join(value.lower().split())


def find_tree_table(document, plot_no: int):
    # Source report orders each inventory table at 2*Tn; T4's coordinate
    # table is split over a page, but its inventory remains at index 8.
    table = document.tables[plot_no * 2]
    if "agb (kg)" not in " ".join(cell.text.lower() for row in table.rows[:3] for cell in row.cells):
        raise ValueError(f"Cannot locate inventory table for T{plot_no}")
    return table


def inventory_rows(table, plot_id: str) -> list[dict[str, str]]:
    header_index = None
    indices = {}
    for row_index, row in enumerate(table.rows):
        values = [normalized_header(cell.text) for cell in row.cells]
        if any(value in {"no.", "no"} for value in values) and "diameter (cm)" in values and "agb (kg)" in values:
            header_index = row_index
            for key, aliases in TREE_HEADERS.items():
                for column_index, value in enumerate(values):
                    if value in aliases:
                        indices[key] = column_index
                        break
            break
    if header_index is None or len(indices) != len(TREE_HEADERS):
        raise ValueError(f"Inventory headers missing for {plot_id}")

    records = []
    for row in table.rows[header_index + 1 :]:
        cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
        if len(cells) <= max(indices.values()):
            continue
        try:
            tree_number = int(cells[indices["tree_id"]])
            circumference = localized_number(cells[indices["circumference_cm"]])
            dbh = localized_number(cells[indices["dbh_cm"]])
            agb = localized_number(cells[indices["agb_kg"]])
            bgb = localized_number(cells[indices["bgb_kg"]])
        except (ValueError, IndexError):
            continue
        records.append(
            {
                "plot_id": plot_id,
                "tree_id": f"{plot_id}-{tree_number:02d}",
                "species": cells[indices["species"]] or "Hevea brasiliensis",
                "circumference_cm": circumference,
                "dbh_cm": dbh,
                "agb_kg": agb,
                "bgb_kg": bgb,
            }
        )
    return records


def shoelace_area(points: list[list[float]]) -> float:
    return abs(
        sum(
            points[index][0] * points[(index + 1) % len(points)][1]
            - points[(index + 1) % len(points)][0] * points[index][1]
            for index in range(len(points))
        )
    ) / 2


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    document = Document(args.report)
    polygons = find_plot_polygons(document)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    source_hash = hashlib.sha256(args.report.read_bytes()).hexdigest()
    transform = Transformer.from_crs("EPSG:32748", "EPSG:4326", always_xy=True)

    features = []
    summaries = []
    csv_rows = []
    duplicate_keys: dict[tuple[str, str], dict[str, str]] = {}
    duplicate_count = 0
    for index in range(1, 11):
        plot_id = f"T{index}"
        points = polygons[plot_id]
        area_m2 = shoelace_area(points)
        if abs(area_m2 - 400) > 40:
            raise ValueError(f"{plot_id}: GNSS polygon area {area_m2:.2f} m2 is outside 20x20m tolerance")
        closed = points + [points[0]]
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "plot_id": plot_id,
                    "transect_id": plot_id,
                    "nominal_width_m": 20,
                    "nominal_height_m": 20,
                    "nominal_area_m2": 400,
                    "gnss_polygon_area_m2": round(area_m2, 3),
                    "coordinate_source": "Laporan Survei PT Dahana 2026, four GNSS corners",
                    "source_sha256": source_hash,
                },
                "geometry": {"type": "Polygon", "coordinates": [closed]},
            }
        )
        trees = inventory_rows(find_tree_table(document, index), plot_id)
        tree_keys = set()
        plot_tree_count = 0
        computed_agb_kg = computed_bgb_kg = 0.0
        source_agb_kg = source_bgb_kg = 0.0
        for row in trees:
            key = (row["plot_id"], row["tree_id"])
            if key in duplicate_keys:
                if duplicate_keys[key] != row:
                    raise ValueError(f"Conflicting duplicate tree key: {key}")
                duplicate_count += 1
                continue
            duplicate_keys[key] = dict(row)
            tree_keys.add(key)
            plot_tree_count += 1
            dbh = row["dbh_cm"]
            derived_agb = 3.42 * dbh**1.15
            derived_bgb = 0.207 * dbh**1.668
            carbon_agb = derived_agb * 0.47
            carbon_bgb = derived_bgb * 0.47
            computed_agb_kg += derived_agb
            computed_bgb_kg += derived_bgb
            source_agb_kg += row["agb_kg"]
            source_bgb_kg += row["bgb_kg"]
            row.update(
                {
                    "carbon_agb_kg": carbon_agb,
                    "carbon_bgb_kg": carbon_bgb,
                    "survey_year": 2026,
                    "formula_version": "Saragih-2016-AGB-3.42xDBH^1.15;Yang-2017-BGB-0.207xDBH^1.668",
                    "source_document": "Laporan Survei PT Dahana.docx",
                    "source_sha256": source_hash,
                    "source_report_agb_kg": row["agb_kg"],
                    "source_report_bgb_kg": row["bgb_kg"],
                    "derived_agb_kg": derived_agb,
                    "derived_bgb_kg": derived_bgb,
                    "carbon_fraction": 0.47,
                }
            )
            csv_rows.append(row)
        twice_area = sum(
            points[index][0] * points[(index + 1) % len(points)][1]
            - points[(index + 1) % len(points)][0] * points[index][1]
            for index in range(len(points))
        )
        centroid_x = sum(
            (points[index][0] + points[(index + 1) % len(points)][0])
            * (points[index][0] * points[(index + 1) % len(points)][1]
               - points[(index + 1) % len(points)][0] * points[index][1])
            for index in range(len(points))
        ) / (3 * twice_area)
        centroid_y = sum(
            (points[index][1] + points[(index + 1) % len(points)][1])
            * (points[index][0] * points[(index + 1) % len(points)][1]
               - points[(index + 1) % len(points)][0] * points[index][1])
            for index in range(len(points))
        ) / (3 * twice_area)
        lon, lat = transform.transform(centroid_x, centroid_y)
        for row in csv_rows[-plot_tree_count:] if plot_tree_count else []:
            row["latitude"] = f"{lat:.8f}"
            row["longitude"] = f"{lon:.8f}"
            row["plot_area_m2"] = f"{area_m2:.3f}"
        carbon_agb_kg = computed_agb_kg * 0.47
        carbon_bgb_kg = computed_bgb_kg * 0.47
        summaries.append(
            {
                "plot_id": plot_id,
                "tree_count": plot_tree_count,
                "area_m2": round(area_m2, 3),
                "area_ha": area_m2 / 10000,
                "source_table_agb_kg_sum": round(source_agb_kg, 3),
                "formula_agb_kg_sum": round(computed_agb_kg, 3),
                "source_table_bgb_kg_sum": round(source_bgb_kg, 3),
                "formula_bgb_kg_sum": round(computed_bgb_kg, 3),
                "carbon_agb_kg_plot": round(carbon_agb_kg, 3),
                "carbon_agb_mg_c_ha": round((carbon_agb_kg / 1000) / (area_m2 / 10000), 6),
                "carbon_bgb_mg_c_ha": round((carbon_bgb_kg / 1000) / (area_m2 / 10000), 6),
                "density_class": "dense" if index in {7, 8, 10} else "medium" if index in {2, 3, 4, 6} else "sparse",
            }
        )

    geojson_path = args.output_dir / "pt_dahana_subang_2026_transects.geojson"
    csv_path = args.output_dir / "pt_dahana_subang_2026_tree_inventory_normalized.csv"
    summary_path = args.output_dir / "pt_dahana_subang_2026_preparation_summary.json"
    geojson_path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "name": "pt_dahana_subang_2026_transects",
                "crs": {"type": "name", "properties": {"name": "EPSG:32748"}},
                "features": features,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    fieldnames = list(csv_rows[0]) if csv_rows else []
    with csv_path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(csv_rows)
    summary = {
        "source_file": args.report.name,
        "source_sha256": source_hash,
        "coordinate_crs": "EPSG:32748",
        "sampling_method": "purposive",
        "nominal_plot_size_m": [20, 20],
        "exact_duplicate_tree_rows_removed": duplicate_count,
        "tree_count": len(csv_rows),
        "plot_count": len(summaries),
        "plots": summaries,
        "field_reference_policy": "Recompute AGB/BGB from reported DBH and documented equations; preserve rounded report AGB/BGB in source_report_* columns.",
        "target_pool": "aboveground_biomass_carbon",
        "unsupported_pools": ["soil_organic_carbon", "litter_carbon", "deadwood_carbon"],
    }
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps({"geojson": str(geojson_path), "csv": str(csv_path), "summary": str(summary_path), **summary}, indent=2))


if __name__ == "__main__":
    main()
