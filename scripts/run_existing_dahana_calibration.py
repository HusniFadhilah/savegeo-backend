"""Validate the repaired Dahana dataset and persist baseline/LOPO calibration runs."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import requests


def poll_run(session: requests.Session, api: str, run_id: str, timeout_s: int = 180) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        response = session.get(f"{api}/admin/carbon-calibration/runs/{run_id}", timeout=30)
        response.raise_for_status()
        run = response.json()
        if run.get("status") in {"complete", "not_computed", "failed"}:
            return run
        time.sleep(1)
    raise TimeoutError(f"Calibration run {run_id} did not finish")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset-id", default="dahana_subang_2026")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--api", default=os.getenv("SAVEGEO_API_URL", "http://localhost:8086/api"))
    args = parser.parse_args()
    username, password = os.getenv("SAVEGEO_ADMIN_USERNAME"), os.getenv("SAVEGEO_ADMIN_PASSWORD")
    if not username or not password:
        raise RuntimeError("Set SAVEGEO_ADMIN_USERNAME and SAVEGEO_ADMIN_PASSWORD")

    api = args.api.rstrip("/")
    session = requests.Session()
    session.headers.update({"Origin": "http://localhost:3000", "Referer": "http://localhost:3000/"})
    login = session.post(f"{api}/admin/auth/login", json={"username": username, "password": password}, timeout=30)
    login.raise_for_status()

    dataset_url = f"{api}/admin/carbon-calibration/datasets/{args.dataset_id}"
    dataset_response = session.get(dataset_url, timeout=60)
    dataset_response.raise_for_status()
    dataset = dataset_response.json()
    plots = dataset.get("plots", [])
    plot_ids = {plot.get("plot_id") for plot in plots}
    embedded_tree_count = sum(len(plot.get("tree_inventory", [])) for plot in plots)
    if len(plots) != 10 or len(plot_ids) != 10 or embedded_tree_count != 90:
        raise RuntimeError(
            f"Dataset readiness blocked: plots={len(plots)}, unique_plot_ids={len(plot_ids)}, "
            f"embedded_tree_count={embedded_tree_count}"
        )
    if any(plot.get("current_model_prediction") is None or plot.get("carbon_agb_mg_c_ha") is None for plot in plots):
        raise RuntimeError("Every plot needs both a field AGB-carbon label and GEDI reference prediction")

    validation_response = session.post(
        f"{api}/admin/carbon-calibration/datasets/{args.dataset_id}/validate", timeout=60
    )
    validation_response.raise_for_status()
    validation = validation_response.json()
    if validation.get("status") != "valid" or validation.get("independent_sample_count") != 10:
        raise RuntimeError(f"Dataset validation is not ready for calibration: {validation}")

    runs = {}
    for method in ("baseline", "linear_calibration"):
        queued = session.post(
            f"{api}/admin/carbon-calibration/runs",
            json={
                "dataset_id": args.dataset_id,
                "method": method,
                "target_pool": "aboveground_biomass_carbon",
                "parameters": {
                    "feature_schema": ["GEDI_L4D 2023 plot mean; AGBD x 0.47; unit Mg C/ha"],
                    "independent_sample_unit": "plot",
                    "sampling_design": "purposive",
                },
            },
            timeout=30,
        )
        if not queued.ok:
            raise RuntimeError(f"Could not queue {method}: HTTP {queued.status_code}; {queued.text[:1000]}")
        run_id = queued.json()["id"]
        runs[method] = poll_run(session, api, run_id)

    result = {
        "dataset_id": args.dataset_id,
        "dataset_status": validation.get("status"),
        "file_count": len(dataset.get("files", [])),
        "plot_count": len(plots),
        "tree_count": embedded_tree_count,
        "validation": validation,
        "runs": runs,
        "model_lifecycle": "linear calibration remains experimental and inactive",
        "limitations": [
            "GEDI L4D is a 30 m imputed reference raster; field plots are nominally 20 x 20 m.",
            "Reference year 2023 differs from the field survey year 2026.",
            "The ten plots are purposive; LOPO is exploratory rather than independent external validation.",
            "Only aboveground biomass carbon is calibrated; BGB is allometry-derived and SOC/litter/deadwood are unmeasured.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
