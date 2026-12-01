"""Bounded SamGeo jobs; raster reads stay in the API environment, ML is isolated."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
from uuid import UUID, uuid4
from pyproj import Geod
from shapely.geometry import shape

import numpy as np
import rasterio
from rasterio.features import geometry_mask, shapes
from rasterio.transform import rowcol
from rasterio.warp import transform, transform_geom
from rio_tiler.io import Reader

from app.services.gee_common import AnalysisError
from app.services import imagery_service as imagery
from app.services.local_imagery_tile_service import resolve_local_raster_path
from app.core.model_worker import model_worker_environment
from app.services import samgeo_isolation as isolation

ROOT = Path(__file__).resolve().parents[2]
JOB_ROOT = ROOT / "var" / "samgeo"
logger = logging.getLogger(__name__)


def _python() -> str:
    configured = os.getenv("SAMGEO_PYTHON")
    if configured:
        return configured
    from importlib.util import find_spec
    if find_spec("samgeo"):
        return sys.executable
    for name in (".venv-samgeo", ".venv-py312-test"):
        candidate = ROOT / name / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if candidate.exists():
            return str(candidate)
    return sys.executable


def _worker_environment(checkpoint_dir: Path) -> dict[str, str]:
    """Build a minimal environment for optional third-party model code."""
    return model_worker_environment(checkpoint_dir)


def _execute_worker(command: list[str], *, folder: Path, checkpoint_dir: Path) -> subprocess.CompletedProcess:
    """Run the optional model worker with bounded time and no app secrets."""
    return subprocess.run(
        command,
        cwd=str(folder),
        env=_worker_environment(checkpoint_dir),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )


def capabilities() -> dict:
    try:
        result = subprocess.run(
            [_python(), "-c", "import importlib.util,json; print(json.dumps({m:bool(importlib.util.find_spec(m)) for m in ['samgeo','torch','transformers','torchvision','segment_anything']}))"],
            capture_output=True, timeout=15, stdin=subprocess.DEVNULL,
            cwd=str(ROOT), env=model_worker_environment(JOB_ROOT / "checkpoints"),
        )
        modules = json.loads(result.stdout) if result.returncode == 0 else {}
        ready = all(modules.get(m) for m in ("samgeo", "torch"))
        prompt_ready = ready and all(modules.get(m) for m in ("transformers", "torchvision", "segment_anything"))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        ready = False
        prompt_ready = False
    return {"available": ready, "model": "SAM ViT-B / Grounding DINO Tiny", "max_size": 1024,
            "modes": (["automatic", "prompt_based"] if prompt_ready else ["automatic"]) if ready else [], "classes": ["building", "road", "water", "tree", "crop", "bare_land", "custom_prompt"],
            "message": "" if ready else "SamGeo belum tersedia pada server. Pasang extra samgeo atau atur SAMGEO_PYTHON."}


def _write_json(path: Path, value: dict) -> None:
    if path.exists() and "owner" not in value:
        previous_owner = json.loads(path.read_text(encoding="utf-8")).get("owner")
        if previous_owner:
            value = {**value, "owner": previous_owner}
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def get_job(job_id: str, owner: str | None = None) -> dict:
    try:
        job_id = str(UUID(job_id))
    except ValueError as exc:
        raise AnalysisError("ID segmentasi tidak valid", 400) from exc
    path = JOB_ROOT / job_id / "status.json"
    if not path.exists():
        raise AnalysisError("Hasil segmentasi tidak ditemukan atau sudah kedaluwarsa", 404)
    status = json.loads(path.read_text(encoding="utf-8"))
    if owner is not None and status.get("owner") != owner:
        raise AnalysisError("Hasil segmentasi tidak ditemukan atau sudah kedaluwarsa", 404)
    status.pop("owner", None)
    if status["status"] == "running" and time.time() - path.stat().st_mtime > 1800:
        return {"job_id": job_id, "status": "failed", "message": "Pekerjaan terhenti atau melewati batas waktu server."}
    return status


def start_job(data: dict, owner: str = "disaster-viewer") -> dict:
    if not (data.get("item_url") or data.get("local_file_path")) or not data.get("aoi"):
        raise AnalysisError("Scene COG/GeoTIFF dan AOI diperlukan untuk segmentasi", 400)
    mode = str(data.get("mode") or "automatic")
    if mode not in {"automatic", "prompt_based"}:
        raise AnalysisError("mode segmentasi harus automatic atau prompt_based", 422)
    prompt = str(data.get("prompt") or data.get("class_label") or "").strip()
    if mode == "prompt_based" and not prompt:
        raise AnalysisError("prompt atau class_label wajib untuk mode prompt_based", 422)
    if data.get("confidence_threshold") is not None and not 0 <= float(data["confidence_threshold"]) <= 1:
        raise AnalysisError("confidence_threshold harus berada di antara 0 dan 1", 422)
    provider_key = str(data.get("provider_key") or "")
    if data.get("item_url"):
        if provider_key in imagery.COMMERCIAL_PROVIDER_KEYS:
            imagery._readable_stac_asset_href(data["item_url"], data.get("asset_key") or "visual", provider_key)
        else:
            imagery._validate_public_http_url(data["item_url"], "URL scene")
    else:
        if not data.get("_uploaded_local_file"):
            raise AnalysisError("Gunakan upload GeoTIFF untuk segmentasi lokal; path server tidak boleh dikirim oleh klien", 422)
        try:
            data["local_file_path"] = str(resolve_local_raster_path(str(data["local_file_path"])))
        except Exception as exc:
            raise AnalysisError("GeoTIFF lokal tidak ditemukan atau berada di luar direktori raster yang diizinkan", 422) from exc
    imagery._aoi_payload_to_bbox(data["aoi"])
    imagery._parse_cog_bands(data.get("bands"))
    imagery._parse_cog_rescale(data.get("rescale"), 3)
    capability = capabilities()
    if not capability["available"]:
        raise AnalysisError(capability["message"], 503)
    if mode not in capability["modes"]:
        raise AnalysisError("Runtime prompt belum lengkap; pasang transformers dan torchvision dalam environment SAMGEO_PYTHON", 503)
    JOB_ROOT.mkdir(parents=True, exist_ok=True)
    if isolation.container_isolation_enabled() and not isolation.runner_alive(JOB_ROOT):
        raise AnalysisError("Runner SamGeo terisolasi tidak aktif. Hubungi administrator.", 503)
    lock = JOB_ROOT / "running.lock"
    if lock.exists() and time.time() - lock.stat().st_mtime > 1800:
        lock.unlink(missing_ok=True)
    try:
        # A filesystem lock also limits concurrent inference across API workers.
        with lock.open("x") as stream:
            stream.write(str(time.time()))
    except FileExistsError as exc:
        raise AnalysisError("SamGeo sedang memproses scene lain. Coba lagi setelah selesai.", 409) from exc
    job_id = str(uuid4())
    folder = JOB_ROOT / job_id
    try:
        folder.mkdir()
        status = {"job_id": job_id, "status": "running", "message": "Membaca citra dan menyiapkan model segmentasi", "owner": owner,
                  "mode": mode, "prompt": prompt or None, "validation_status": "review_required"}
        _write_json(folder / "status.json", status)
        threading.Thread(target=_run_job, args=(folder, data), daemon=True).start()
    except Exception:
        lock.unlink(missing_ok=True)
        raise
    return {key: value for key, value in status.items() if key != "owner"}


def _run_job(folder: Path, data: dict) -> None:
    try:
        result = segment(data, folder)
        _write_json(folder / "status.json", {"job_id": folder.name, "status": "complete", "result": result})
    except Exception as exc:  # avoid logging arbitrary third-party exception text
        logger.error("SamGeo job failed exception_type=%s", type(exc).__name__)
        _write_json(folder / "status.json", {"job_id": folder.name, "status": "failed", "message": "Segmentasi gagal. Coba lagi atau hubungi administrator."})
    finally:
        for filename in ("input.tif", "mask.tif", "request.json", "result.json"):
            (folder / filename).unlink(missing_ok=True)
        (JOB_ROOT / "running.lock").unlink(missing_ok=True)
        if data.get("cleanup_local_file") and data.get("local_file_path"):
            Path(data["local_file_path"]).unlink(missing_ok=True)


def segment(data: dict, folder: Path) -> dict:
    href = str(resolve_local_raster_path(data["local_file_path"])) if data.get("local_file_path") else imagery._readable_stac_asset_href(
        data["item_url"], data.get("asset_key") or "visual", data.get("provider_key") or None
    )
    bounds = imagery._aoi_payload_to_bbox(data["aoi"])
    indexes = imagery._parse_cog_bands(data.get("bands"))
    from app.providers.local_raster_provider import safe_raster_source
    with safe_raster_source(href) as local_path:
        with Reader(local_path) as reader:
            if indexes is None:
                indexes = list(range(1, min(reader.dataset.count, 3) + 1))
            image = reader.part(bounds, bounds_crs="EPSG:4326", dst_crs="EPSG:3857",
                                max_size=1024, indexes=indexes)
    if image.data.shape[0] not in (1, 3):
        raise AnalysisError("Segmentasi memerlukan satu band atau tiga band RGB", 400)
    pixels = image.data
    valid = image.mask > 0
    aoi = data["aoi"]
    geometry = aoi.get("geometry", aoi)
    projected = transform_geom("EPSG:4326", image.crs, geometry)
    valid &= geometry_mask([projected], out_shape=valid.shape, transform=image.transform, invert=True)
    if not valid.any():
        raise AnalysisError("Tidak ada piksel scene yang valid di dalam AOI", 400)
    ranges = imagery._parse_cog_rescale(data.get("rescale"), pixels.shape[0])
    raw_threshold = data.get("confidence_threshold")
    confidence_threshold = float(raw_threshold) if isinstance(raw_threshold, (int, float)) and not isinstance(raw_threshold, bool) else 0.5
    if not math.isfinite(confidence_threshold) or not 0 <= confidence_threshold <= 1:
        raise AnalysisError("Ambang keyakinan harus berada pada rentang 0-1", 400)
    rgb = np.zeros(pixels.shape, dtype="uint8")
    for index, band in enumerate(pixels):
        if ranges:
            low, high = ranges[index]
        elif pixels.dtype == np.uint8:
            low, high = 0.0, 255.0
        else:
            low, high = float(np.quantile(band[valid], 0.02)), float(np.quantile(band[valid], 0.98))
        rgb[index] = np.clip((band.astype("float32") - low) * 255 / max(float(high - low), 1), 0, 255).astype("uint8")
    rgb[:, ~valid] = 0
    if rgb.shape[0] == 1:
        rgb = np.repeat(rgb, 3, axis=0)
    input_path = folder / "input.tif"
    output_path = folder / "mask.tif"
    with rasterio.open(input_path, "w", driver="GTiff", height=rgb.shape[1], width=rgb.shape[2],
                       count=3, dtype="uint8", crs=image.crs, transform=image.transform) as dataset:
        dataset.write(rgb)
    try:
        checkpoint_dir = JOB_ROOT / "checkpoints"
        if isolation.container_isolation_enabled():
            if not isolation.runner_alive(JOB_ROOT):
                raise AnalysisError("Runner SamGeo terisolasi tidak aktif. Hubungi administrator.", 503)
            outcome = isolation.submit_and_wait(JOB_ROOT, folder, mode=str(data.get("mode") or "automatic"),
                                                prompt=str(data.get("prompt") or ""), confidence=confidence_threshold)
            returncode = int(outcome.get("returncode", 1))
            stderr_digest = str(outcome.get("stderr_sha256") or outcome.get("reason") or "-")
        else:
            command = [_python(), str(Path(__file__).with_name("samgeo_worker.py")), str(input_path), str(output_path),
                       str(checkpoint_dir), str(data.get("mode") or "automatic"),
                       str(data.get("prompt") or ""), str(confidence_threshold)]
            completed = _execute_worker(command, folder=folder, checkpoint_dir=checkpoint_dir)
            returncode = completed.returncode
            stderr_digest = hashlib.sha256((completed.stderr or "").encode("utf-8", errors="replace")).hexdigest()[:16]
    except subprocess.TimeoutExpired as exc:
        raise AnalysisError("SamGeo melewati batas 15 menit. Coba AOI yang lebih kecil.", 504) from exc
    if returncode == 124:
        raise AnalysisError("SamGeo melewati batas 15 menit. Coba AOI yang lebih kecil.", 504)
    if returncode:
        logger.error("SamGeo worker failed exit_code=%s stderr_sha256=%s", returncode, stderr_digest)
        raise AnalysisError("SamGeo gagal menjalankan model. Periksa instalasi, unduhan checkpoint, dan log backend.", 502)
    with rasterio.open(output_path) as dataset:
        labels = dataset.read(1).astype("int32")
    labels[~valid] = 0
    automatic_labels = np.unique(labels[labels > 0])
    selected_mask = labels > 0
    seed_points = data.get("seed_points") or []
    selected_labels = automatic_labels
    if seed_points:
        valid_points = [
            point for point in seed_points
            if isinstance(point, (list, tuple)) and len(point) >= 2
        ]
        selected_ids: set[int] = set()
        if valid_points:
            xs, ys = transform(
                "EPSG:4326",
                image.crs,
                [float(point[0]) for point in valid_points],
                [float(point[1]) for point in valid_points],
            )
            radius = max(1, min(int(data.get("seed_radius_px", 12)), 64))
            for x, y in zip(xs, ys):
                row, col = rowcol(image.transform, x, y)
                row_min, row_max = max(0, row - radius), min(labels.shape[0], row + radius + 1)
                col_min, col_max = max(0, col - radius), min(labels.shape[1], col + radius + 1)
                selected_ids.update(int(value) for value in np.unique(labels[row_min:row_max, col_min:col_max]) if value > 0)
        selected_labels = np.asarray(sorted(selected_ids), dtype="int32")
        selected_mask = np.isin(labels, selected_labels) if selected_ids else np.zeros(labels.shape, dtype=bool)

    features: list[dict[str, Any]] = []
    vertex_count = 0
    for geometry, label in shapes(labels, mask=selected_mask, transform=image.transform):
        vertex_count += sum(len(ring) for ring in geometry["coordinates"])
        if len(features) >= 5000 or vertex_count > 250_000:
            raise AnalysisError("Hasil segmentasi terlalu kompleks. Gunakan potongan AOI lebih kecil.", 422)
        features.append({"type": "Feature", "geometry": transform_geom(image.crs, "EPSG:4326", geometry),
                         "properties": {"segment_id": int(label), "model": "SAM ViT-B",
                                        "class_label": data.get("class_label") or data.get("prompt"),
                                         "detection_threshold": confidence_threshold,
                                        "seeded_by": "MODIS FireMask" if seed_points else "automatic"}})
    area_ha = sum(abs(Geod(ellps="WGS84").geometry_area_perimeter(shape(feature["geometry"]))[0])/10000 for feature in features)
    effective_resolution = abs(image.transform.a)*math.cos(math.radians((bounds[1]+bounds[3])/2))
    return {"type": "FeatureCollection", "features": features,
            "metadata": {"scene": data.get("scene_id") or data.get("item_url") or "uploaded-raster", "imagery_id": data.get("imagery_id"), "acquisition_date": data.get("acquisition_date"), "source_resolution_m": data.get("source_resolution_m"), "effective_resolution_m": effective_resolution, "candidate_area_ha": area_ha, "aoi": aoi,
                         "asset": data.get("asset_key"), "width": rgb.shape[2],
                         "height": rgb.shape[1], "model": "SAM ViT-B",
                         "automatic_object_count": int(automatic_labels.size),
                         "object_count": int(selected_labels.size),
                         "seed_count": len(seed_points),
                         "selection_method": "MODIS-seeded SAM" if seed_points else str(data.get("mode") or "automatic"),
                         "prompt": data.get("prompt") or data.get("class_label"),
                          "confidence_threshold": confidence_threshold,
                         "validation_status": "review_required",
                         "semantics": "building_footprint_candidate" if str(data.get("class_label") or data.get("prompt") or "").casefold() == "building" else "candidate_object"}}
