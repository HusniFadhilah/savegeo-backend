"""IBM Granite geospatial biomass inference on NASA HLS L30 composites.

This optional path is intentionally isolated from the existing Sentinel-2 and
STAC estimators. It follows IBM's published TerraTorch inference entry point,
uses the training band order/normalization from the supplied official config,
and reports carbon density only after converting predicted AGB by 0.47.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from urllib.parse import urlencode

import numpy as np
import requests
from sqlalchemy.orm import Session

from app.registries.granite_biomass_registry import (
    MODEL_NAME,
    MODEL_REPO,
    MODEL_REVISION,
    TARGET_DATASET,
    OFFICIAL_CHECKPOINT_SHA256,
    granite_biomass_paths,
)
from app.services import config_service
from app.services.gee_common import AnalysisError, create_geometry_from_payload, geometry_area_ha
from app.core.public_http import public_http
from app.core.model_worker import model_worker_environment

logger = logging.getLogger(__name__)

HLS_COLLECTION = "NASA/HLS/HLSL30/v002"
HLS_SOURCE_BANDS = ("B2", "B3", "B4", "B5", "B6", "B7")
MODEL_BANDS = ("BLUE", "GREEN", "RED", "NIR_NARROW", "SWIR_1", "SWIR_2")
PREDICT_DATASET_BANDS = ["-1", *MODEL_BANDS, "-1", "-1", "-1", "-1"]
CARBON_FRACTION = 0.47
MODEL_SCALE_M = 30
GRANITE_SINGLE_RASTER_AREA_LIMIT_HA = 25_000  # Larger AOIs use queued chunked inference.
MAX_RASTER_PIXELS = 300_000
MAX_DOWNLOAD_BYTES = 30 * 1024 * 1024
MAX_MODEL_CHECKPOINT_BYTES = 400 * 1024 * 1024
MAX_MODEL_CONFIG_BYTES = 128 * 1024
GRANITE_BATCH_TILE_AREA_KM2 = 180.0
GRANITE_BATCH_TILES_PER_ATTEMPT = 2
MAX_GRANITE_BATCH_TILES = 50_000
MAX_GRANITE_BATCH_CANDIDATE_CELLS = 1_000_000
GRANITE_DENSITY_SAMPLE_LIMIT = 100_000
GRANITE_DENSITY_SAMPLE_PER_CHUNK_LIMIT = 4_096
GRANITE_PREDICTION_ID_RE = re.compile(r"^[a-f0-9]{32}$")
GRANITE_JOB_ID_RE = re.compile(r"^[a-f0-9-]{36}$")
GRANITE_DEFAULT_PALETTE = ["#440154", "#414487", "#2a788e", "#22a884", "#7ad151", "#fde725"]
_MODEL_LOCK = threading.RLock()
_PREDICTION_SOURCES_LOCK = threading.RLock()
_PREDICTION_SOURCES_CACHE: dict[str, tuple[int, int, list[tuple[Path, tuple[float, float, float, float] | None]]]] = {}
_ROOT = Path(__file__).resolve().parents[2]
_WORKER = _ROOT / "scripts" / "granite_worker.py"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _download_official_asset(destination: Path, filename: str, *, max_bytes: int, expected_sha256: str | None = None) -> None:
    """Download one pinned IBM artifact atomically; verify the binary checkpoint."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_file():
        if expected_sha256 is None and 0 < destination.stat().st_size <= max_bytes:
            return
        if expected_sha256 and _sha256(destination).lower() == expected_sha256.lower():
            return

    url = f"https://huggingface.co/{MODEL_REPO}/resolve/{MODEL_REVISION}/{filename}"
    temp_path = destination.with_name(f".{destination.name}.{os.getpid()}.{threading.get_ident()}.part")
    digest = hashlib.sha256()
    byte_count = 0
    try:
        response = public_http.download_to_file(
            url, temp_path, max_bytes=max_bytes,
            allowed_redirect_hosts={"huggingface.co", "xethub.hf.co", "cdn.hf.co"},
            timeout=(20, 300), headers={"User-Agent": "SAVEGEO/IBM-Granite-setup"},
        )
        response.raise_for_status()
        byte_count = temp_path.stat().st_size
        with temp_path.open("rb") as downloaded:
            for block in iter(lambda: downloaded.read(1024 * 1024), b""):
                digest.update(block)
        if byte_count == 0:
            raise AnalysisError("IBM Hugging Face mengembalikan artefak model kosong.", 503)
        if expected_sha256 and digest.hexdigest().lower() != expected_sha256.lower():
            raise AnalysisError("Checkpoint IBM Granite tidak cocok dengan SHA-256 resmi.", 503)
        os.replace(temp_path, destination)
    except AnalysisError:
        raise
    except requests.RequestException as exc:
        logger.warning("IBM Granite artifact download failed (%s)", type(exc).__name__)
        raise AnalysisError("Checkpoint atau konfigurasi IBM Granite tidak dapat diunduh dari Hugging Face.", 503) from exc
    except (OSError, ValueError) as exc:
        logger.exception("Could not store IBM Granite model artifact")
        raise AnalysisError("Artefak IBM Granite tidak dapat disimpan di direktori model server.", 503) from exc
    finally:
        temp_path.unlink(missing_ok=True)


def _ensure_model_assets(paths: tuple[Path, Path, str]) -> tuple[Path, Path, str]:
    checkpoint, config, expected_sha256 = paths
    asset_dir = checkpoint.parent
    asset_dir.mkdir(parents=True, exist_ok=True)
    lock_path = asset_dir / ".ibm-granite-download.lock"
    lock_deadline = time.monotonic() + 900
    lock_owned = False

    while not lock_owned:
        if checkpoint.is_file() and config.is_file() and _sha256(checkpoint).lower() == expected_sha256.lower():
            return checkpoint, config, expected_sha256
        try:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(lock_fd)
            lock_owned = True
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 1800:
                    lock_path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= lock_deadline:
                raise AnalysisError("Unduhan model IBM Granite masih berjalan terlalu lama. Coba lagi nanti.", 503)
            time.sleep(1)
        except OSError as exc:
            logger.exception("Could not create IBM Granite artifact lock")
            raise AnalysisError("Direktori model IBM Granite tidak dapat disiapkan.", 503) from exc

    try:
        _download_official_asset(
            checkpoint,
            "biomass_model.ckpt",
            max_bytes=MAX_MODEL_CHECKPOINT_BYTES,
            expected_sha256=expected_sha256 or OFFICIAL_CHECKPOINT_SHA256,
        )
        _download_official_asset(config, "config.yaml", max_bytes=MAX_MODEL_CONFIG_BYTES)
        if _sha256(checkpoint).lower() != expected_sha256.lower():
            raise AnalysisError("Checkpoint IBM Granite tidak lolos verifikasi SHA-256.", 503)
        return checkpoint, config, expected_sha256
    finally:
        lock_path.unlink(missing_ok=True)


def _run_model_inference(
    input_dir: Path,
    checkpoint: Path,
    config: Path,
    output_path: Path,
    *,
    return_output_files: bool = False,
) -> list[str] | list[tuple[str, str]]:
    python = os.getenv("GRANITE_PYTHON", sys.executable)
    metadata_path = output_path.with_suffix(".json")
    try:
        completed = subprocess.run(
            [
                str(python),
                str(_WORKER),
                str(input_dir),
                str(checkpoint),
                str(config),
                str(output_path),
                str(metadata_path),
                json.dumps(PREDICT_DATASET_BANDS),
            ],
            capture_output=True,
            text=True,
            timeout=900,
            cwd=str(output_path.parent),
            env=model_worker_environment(checkpoint.parent),
            stdin=subprocess.DEVNULL,
            check=False,
        )
        if completed.returncode != 0:
            stderr_digest = hashlib.sha256((completed.stderr or "").encode("utf-8", errors="replace")).hexdigest()[:16]
            logger.error("IBM Granite worker failed exit_code=%s stderr_sha256=%s", completed.returncode, stderr_digest)
            raise subprocess.CalledProcessError(completed.returncode, _WORKER)
        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
        filenames = payload.get("filenames")
        if not isinstance(filenames, list) or any(not isinstance(name, str) for name in filenames):
            raise ValueError("invalid worker response")
        if return_output_files:
            output_files = payload.get("output_files")
            if (
                not isinstance(output_files, list)
                or len(output_files) != len(filenames)
                or any(
                    not isinstance(name, str)
                    or Path(name).name != name
                    or not name.endswith(".npy")
                    for name in output_files
                )
            ):
                raise ValueError("invalid worker output list")
            return list(zip(filenames, output_files, strict=True))
        return filenames
    except subprocess.TimeoutExpired as exc:
        logger.warning("IBM Granite worker timed out")
        raise AnalysisError("Inferensi IBM Granite melewati batas waktu server.", 503) from exc
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        logger.error("IBM Granite worker failed (%s)", type(exc).__name__)
        raise AnalysisError("Inferensi IBM Granite gagal. Periksa runtime TerraTorch di server.", 503) from exc


def _analysis_period(data: dict[str, Any]) -> tuple[int, int, int, str, str]:
    from datetime import UTC, datetime

    now_year = datetime.now(UTC).year
    try:
        year = int(data.get("year", now_year))
        start_month = int(data.get("start_month", 1))
        end_month = int(data.get("end_month", 12))
    except (TypeError, ValueError, OverflowError) as exc:
        raise AnalysisError("Tahun dan bulan analisis harus berupa bilangan bulat.", 400) from exc
    if year < 2013 or year > now_year or not (1 <= start_month <= end_month <= 12):
        raise AnalysisError("Rentang waktu HLS harus valid dan berada antara 2013 hingga tahun berjalan.", 400)
    start_date = f"{year}-{start_month:02d}-01"
    if end_month == 12:
        end_date = f"{year + 1}-01-01"
    else:
        end_date = f"{year}-{end_month + 1:02d}-01"
    return year, start_month, end_month, start_date, end_date


def _granite_requires_batch(aoi, area_ha: float) -> bool:
    """Batch large AOIs and small, widely separated geometries by raster envelope size."""
    if area_ha > GRANITE_SINGLE_RASTER_AREA_LIMIT_HA:
        return True
    try:
        envelope_area_ha = geometry_area_ha(aoi.bounds(maxError=100))
    except Exception as exc:  # noqa: BLE001 - direct analysis can still report the provider error.
        logger.debug("IBM Granite AOI envelope size could not be estimated (%s)", type(exc).__name__)
        return False
    envelope_pixels = float(envelope_area_ha) * 10_000 / (MODEL_SCALE_M**2)
    # Leave headroom below the per-raster limit for projection and edge pixels.
    return envelope_pixels > MAX_RASTER_PIXELS * 0.8


def _hls_composite(aoi, start_date: str, end_date: str):
    import ee

    def clear_land(image):
        fmask = image.select("Fmask")
        # Fmask bits 1..5 mean cloud, cloud adjacency, shadow, snow/ice, water.
        invalid_bits = (1 << 1) | (1 << 2) | (1 << 3) | (1 << 4) | (1 << 5)
        valid = fmask.bitwiseAnd(invalid_bits).eq(0)
        return image.updateMask(valid).select(HLS_SOURCE_BANDS, MODEL_BANDS)

    collection = (
        ee.ImageCollection(HLS_COLLECTION)
        .filterBounds(aoi)
        .filterDate(start_date, end_date)
        .map(clear_land)
    )
    count = int(collection.size().getInfo())
    if count == 0:
        raise AnalysisError("Tidak ada citra NASA HLS L30 pada AOI dan periode yang dipilih.", 422)

    composite = collection.median().select(MODEL_BANDS)
    # HLS reflectance is stored in 0..1 units; IBM's training config expects
    # surface-reflectance integer values in the 0..10000 range.
    scaled = composite.multiply(10_000).toInt16().clip(aoi)
    common_valid = scaled.mask().reduce(ee.Reducer.min()).rename("valid").unmask(0)
    return scaled.addBands(common_valid).unmask(0), count


def _download_hls_raster(
    image, aoi, destination: Path, *, raster_name: str = "granite_hls_input.tif",
) -> tuple[Path, int]:
    import rasterio

    download_path = None
    try:
        url = image.getDownloadURL({
            "bands": [*MODEL_BANDS, "valid"],
            "region": aoi,
            "scale": MODEL_SCALE_M,
            "format": "GEO_TIFF",
            "filePerBand": False,
        })
        download_path = destination / f".granite-hls-{os.getpid()}-{threading.get_ident()}.part"
        response = public_http.download_to_file(
            url, download_path, max_bytes=MAX_DOWNLOAD_BYTES,
            allowed_redirect_hosts={"earthengine.googleapis.com", "storage.googleapis.com", "googleusercontent.com"},
            timeout=(20, 180), headers={"User-Agent": "SAVEGEO/IBM-Granite-HLS"},
        )
        response.raise_for_status()
        payload = download_path.read_bytes()
    except AnalysisError:
        raise
    except requests.RequestException as exc:
        logger.warning("IBM Granite HLS download failed (%s)", type(exc).__name__)
        raise AnalysisError("Data NASA HLS sementara tidak dapat diunduh dari Earth Engine.", 503) from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("IBM Granite HLS export failed (%s)", type(exc).__name__)
        raise AnalysisError("Earth Engine tidak dapat menyiapkan komposit HLS untuk model IBM Granite.", 422) from exc
    finally:
        if download_path is not None:
            download_path.unlink(missing_ok=True)

    if zipfile.is_zipfile(io.BytesIO(payload)):
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                geotiffs = [name for name in archive.namelist() if name.lower().endswith((".tif", ".tiff"))]
                if len(geotiffs) != 1:
                    raise AnalysisError("Earth Engine tidak mengembalikan satu raster HLS gabungan.", 422)
                if archive.getinfo(geotiffs[0]).file_size > MAX_DOWNLOAD_BYTES:
                    raise AnalysisError("Raster HLS terkompresi melebihi batas unduhan aman.", 413)
                # Read only the expected single TIFF; never extract untrusted ZIP paths.
                payload = archive.read(geotiffs[0])
        except AnalysisError:
            raise
        except (zipfile.BadZipFile, KeyError, OSError) as exc:
            raise AnalysisError("Berkas raster HLS dari Earth Engine tidak valid.", 422) from exc

    if not payload or len(payload) > MAX_DOWNLOAD_BYTES:
        raise AnalysisError("Ukuran raster HLS tidak valid atau melebihi batas aman.", 413)
    if Path(raster_name).name != raster_name or not raster_name.endswith(".tif"):
        raise ValueError("Invalid Granite HLS raster name")
    raster_path = destination / raster_name
    raster_path.write_bytes(payload)
    try:
        with rasterio.open(raster_path) as source:
            if source.count != 7 or source.width < 1 or source.height < 1:
                raise AnalysisError("Raster HLS harus berisi enam band model dan satu mask validitas.", 422)
            if source.width * source.height > MAX_RASTER_PIXELS:
                raise AnalysisError("AOI menghasilkan terlalu banyak piksel untuk inferensi IBM Granite.", 413)
    except AnalysisError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AnalysisError("Raster HLS dari Earth Engine tidak dapat dibaca.", 422) from exc
    return raster_path, len(payload)


def _prepare_model_raster(
    source_path: Path, prediction_dir: Path, *, input_name: str = "hls_l30_aoi.tif",
):
    import rasterio

    if Path(input_name).name != input_name or not input_name.endswith(".tif"):
        raise ValueError("Invalid Granite model input name")
    input_path = prediction_dir / input_name
    with rasterio.open(source_path) as source:
        spectral = source.read((1, 2, 3, 4, 5, 6))
        valid = source.read(7) > 0
        # Match the IBM notebook's 11-channel dataset_bands ordering. Channels
        # marked "-1" are deliberately ignored by TerraTorch's band selector.
        stack = np.zeros((11, source.height, source.width), dtype=np.int16)
        stack[1:7] = spectral
        profile = source.profile.copy()
        profile.update(count=11, dtype="int16", nodata=0, compress="deflate", predictor=2)
        with rasterio.open(input_path, "w", **profile) as target:
            target.write(stack)
    return input_path, valid


def _prediction_array(result: Any) -> np.ndarray:
    value = result
    if hasattr(value, "detach"):
        value = value.detach().cpu().numpy()
    array = np.asarray(value)
    array = np.squeeze(array)
    if array.ndim != 2:
        raise AnalysisError("Format keluaran IBM Granite tidak sesuai untuk raster biomassa.", 422)
    return array.astype(np.float32, copy=False)


def _density_distribution(
    values: np.ndarray,
    *,
    sampled: bool,
    scale_m: int,
    weights: np.ndarray | None = None,
) -> dict[str, Any]:
    """Build the compact density histogram and percentiles used by the stats chart."""
    density = np.asarray(values, dtype=np.float64).reshape(-1)
    density = density[np.isfinite(density)]
    if not density.size:
        return {"histogram": None, "percentiles": {}}
    density_weights = None
    if weights is not None:
        candidate_weights = np.asarray(weights, dtype=np.float64).reshape(-1)
        if candidate_weights.size == density.size and np.isfinite(candidate_weights).all() and np.all(candidate_weights > 0):
            density_weights = candidate_weights
    low = float(np.min(density))
    high = float(np.max(density))
    histogram_low, histogram_high = (low, high) if high > low else (low - 0.5, high + 0.5)
    counts, edges = np.histogram(density, bins=32, range=(histogram_low, histogram_high), weights=density_weights)
    quantile_levels = np.asarray([0.02, 0.05, 0.25, 0.5, 0.75, 0.95, 0.98])
    if density_weights is None:
        quantiles = np.quantile(density, quantile_levels)
    else:
        order = np.argsort(density)
        ordered_density = density[order]
        ordered_weights = density_weights[order]
        cumulative_centers = np.cumsum(ordered_weights) - (ordered_weights / 2)
        quantiles = np.interp(quantile_levels * np.sum(ordered_weights), cumulative_centers, ordered_density)
    return {
        "histogram": {
            "bucket_means": ((edges[:-1] + edges[1:]) / 2).astype(float).tolist(),
            "counts": counts.astype(float).tolist() if density_weights is not None else counts.astype(int).tolist(),
            "pixel_count": int(density.size),
            "sampled": sampled,
            "scale_m": scale_m,
        },
        "percentiles": {
            key: round(float(value), 2)
            for key, value in zip(("p2", "p5", "p25", "median", "p75", "p95", "p98"), quantiles, strict=True)
        },
    }


def _granite_visual_range(
    mode: str,
    configured_min: float,
    configured_max: float,
    minimum: float,
    maximum: float,
    percentiles: dict[str, Any],
) -> tuple[float, float]:
    """Apply the selected AOI stretch or retain the administrator's fixed range."""
    low: Any
    high: Any
    if mode == "admin":
        low, high = configured_min, configured_max
    elif mode == "min_max":
        low, high = minimum, maximum
    elif mode == "p5_95":
        low, high = percentiles.get("p5"), percentiles.get("p95")
    else:
        low, high = percentiles.get("p2"), percentiles.get("p98")
    try:
        low_value, high_value = float(low), float(high)
    except (TypeError, ValueError):
        low_value, high_value = minimum, maximum
    if not math.isfinite(low_value) or not math.isfinite(high_value) or high_value <= low_value:
        low_value, high_value = minimum, maximum
    if high_value <= low_value:
        high_value = low_value + 1.0
    return low_value, high_value


def _sample_granite_chunk_density(state: dict[str, Any], carbon: np.ndarray) -> None:
    """Keep a bounded, evenly spaced per-chunk sample for large-AOI summaries."""
    total_chunks = max(1, int(state.get("chunks_total", 1)))
    per_chunk = max(1, min(GRANITE_DENSITY_SAMPLE_PER_CHUNK_LIMIT, math.ceil(GRANITE_DENSITY_SAMPLE_LIMIT / total_chunks)))
    sample = np.asarray(carbon, dtype=np.float64).reshape(-1)
    if not sample.size:
        return
    if sample.size > per_chunk:
        indices = np.linspace(0, sample.size - 1, num=per_chunk, dtype=np.int64)
        sample = sample[indices]
    target = state.setdefault("density_sample", [])
    target_weights = state.setdefault("density_sample_weights", [])
    remaining = max(0, GRANITE_DENSITY_SAMPLE_LIMIT - len(target))
    if remaining:
        chunk_weight = float(np.asarray(carbon).size / len(sample))
        sample = sample[:remaining]
        target.extend(float(value) for value in sample)
        target_weights.extend([chunk_weight] * len(sample))


def _pixel_area_m2(source) -> float:
    from pyproj import CRS, Geod, Transformer

    transform = source.transform
    pixel_area = abs(transform.a * transform.e - transform.b * transform.d)
    crs = CRS.from_user_input(source.crs) if source.crs else None
    if crs and crs.is_projected:
        units_to_m = crs.axis_info[0].unit_conversion_factor or 1.0
        return pixel_area * units_to_m * units_to_m
    if not crs:
        raise AnalysisError("Raster HLS tidak memiliki sistem koordinat yang dapat dihitung.", 422)
    to_wgs84 = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    col, row = source.width / 2, source.height / 2
    corners = [transform * (col, row), transform * (col + 1, row),
               transform * (col + 1, row + 1), transform * (col, row + 1)]
    lons, lats = zip(*(to_wgs84.transform(x, y) for x, y in corners))
    area, _ = Geod(ellps="WGS84").polygon_area_perimeter(lons, lats)
    return abs(area)


def granite_prediction_path(prediction_id: str) -> Path:
    """Resolve a persisted Granite raster using an opaque, traversal-safe ID."""
    from app.core.config import get_settings

    if not GRANITE_PREDICTION_ID_RE.fullmatch(prediction_id):
        raise FileNotFoundError("Invalid Granite prediction id")
    path = (
        Path(get_settings().model_dir).expanduser().resolve()
        / "granite_biomass_predictions"
        / f"{prediction_id}.tif"
    )
    if not path.is_file():
        raise FileNotFoundError("Granite prediction raster not found")
    return path


def granite_prediction_sources(prediction_id: str) -> list[tuple[Path, tuple[float, float, float, float] | None]]:
    """Resolve either a single prediction raster or safe chunk sources."""
    from app.core.config import get_settings

    if not GRANITE_PREDICTION_ID_RE.fullmatch(prediction_id):
        raise FileNotFoundError("Invalid Granite prediction id")
    root = Path(get_settings().model_dir).expanduser().resolve() / "granite_biomass_predictions"
    single = root / f"{prediction_id}.tif"
    if single.is_file():
        return [(single, None)]
    manifest_path = root / f"{prediction_id}.json"
    if not manifest_path.is_file() or manifest_path.stat().st_size > 32 * 1024 * 1024:
        raise FileNotFoundError("Granite prediction raster not found")
    manifest_stat = manifest_path.stat()
    with _PREDICTION_SOURCES_LOCK:
        cached = _PREDICTION_SOURCES_CACHE.get(prediction_id)
        if cached and cached[:2] == (manifest_stat.st_mtime_ns, manifest_stat.st_size):
            return cached[2]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FileNotFoundError("Granite prediction manifest is unavailable") from exc
    entries = manifest.get("sources") if isinstance(manifest, dict) else None
    if not isinstance(entries, list) or not entries or len(entries) > MAX_GRANITE_BATCH_TILES:
        raise FileNotFoundError("Granite prediction manifest is invalid")
    chunk_root = root / prediction_id
    sources: list[tuple[Path, tuple[float, float, float, float] | None]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name, bounds = entry.get("file"), entry.get("bounds")
        if not isinstance(name, str) or not re.fullmatch(r"chunk-[0-9]{6}\.tif", name):
            continue
        if (
            not isinstance(bounds, list)
            or len(bounds) != 4
            or any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in bounds)
        ):
            continue
        path = chunk_root / name
        if path.is_file():
            normalized_bounds: tuple[float, float, float, float] = (
                float(bounds[0]), float(bounds[1]), float(bounds[2]), float(bounds[3])
            )
            sources.append((path, normalized_bounds))
    if not sources:
        raise FileNotFoundError("Granite prediction chunks are unavailable")
    with _PREDICTION_SOURCES_LOCK:
        if len(_PREDICTION_SOURCES_CACHE) >= 8:
            _PREDICTION_SOURCES_CACHE.pop(next(iter(_PREDICTION_SOURCES_CACHE)))
        _PREDICTION_SOURCES_CACHE[prediction_id] = (manifest_stat.st_mtime_ns, manifest_stat.st_size, sources)
    return sources


def _persist_carbon_raster(
    source_path: Path,
    agb: np.ndarray,
    valid: np.ndarray,
    *,
    output_path: Path | None = None,
) -> str:
    """Store one tiled, overview-enabled raster for fast on-demand map tiles."""
    import rasterio
    from rasterio.enums import Resampling

    from app.core.config import get_settings

    output_dir = Path(get_settings().model_dir).expanduser().resolve() / "granite_biomass_predictions"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_path or output_dir / f"{uuid.uuid4().hex}.tif"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    partial_path = output_path.with_name(f".{output_path.name}.{os.getpid()}.partial.tif")
    nodata = -9999.0
    try:
        with rasterio.open(source_path) as source:
            profile = {
                "driver": "GTiff",
                "width": source.width,
                "height": source.height,
                "count": 1,
                "dtype": "float32",
                "crs": source.crs,
                "transform": source.transform,
                "nodata": nodata,
                "tiled": True,
                "blockxsize": 256,
                "blockysize": 256,
                "compress": "deflate",
                "predictor": 3,
                "BIGTIFF": "IF_SAFER",
            }
            density = np.full((source.height, source.width), nodata, dtype=np.float32)
            density[valid] = np.maximum(agb[valid], 0.0) * CARBON_FRACTION
            with rasterio.open(partial_path, "w", **profile) as output:
                output.write(density, 1)
                output.update_tags(
                    AREA_OR_POINT="Area",
                    model=MODEL_NAME,
                    pool="aboveground_biomass_carbon",
                    unit="Mg C/ha",
                    carbon_fraction=str(CARBON_FRACTION),
                )
                factors = []
                factor = 2
                while factor <= max(source.width, source.height):
                    factors.append(factor)
                    factor *= 2
                if factors:
                    output.build_overviews(factors, Resampling.average)
                    output.update_tags(ns="rio_overview", resampling="average")
        os.replace(partial_path, output_path)
    except Exception as exc:  # noqa: BLE001 - tile assets must not be silently omitted
        partial_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        logger.exception("Could not persist IBM Granite carbon prediction raster")
        raise AnalysisError("Peta hasil IBM Granite tidak dapat disimpan untuk ditampilkan.", 503) from exc
    return output_path.stem


def _granite_batch_directory(job_id: str) -> Path:
    from app.core.config import get_settings

    if not GRANITE_JOB_ID_RE.fullmatch(job_id):
        raise AnalysisError("ID pekerjaan batch IBM Granite tidak valid.", 400)
    try:
        normalized_id = str(uuid.UUID(job_id))
    except ValueError as exc:
        raise AnalysisError("ID pekerjaan batch IBM Granite tidak valid.", 400) from exc
    directory = (
        Path(get_settings().model_dir).expanduser().resolve()
        / "granite_biomass_batches"
        / normalized_id
    )
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_granite_batch_state(directory: Path) -> dict[str, Any] | None:
    path = directory / "state.json"
    if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("schema") == 1 else None


def _create_granite_batch_plan(directory: Path, aoi, original_area_ha: float) -> dict[str, Any]:
    """Partition a large AOI into equal-area cells small enough for Granite."""
    try:
        from pyproj import Transformer
        from shapely.geometry import box, mapping, shape
        from shapely.ops import transform as transform_geometry
        from shapely.prepared import prep

        geometry_info = aoi.getInfo()
        geometry = shape(geometry_info)
        if geometry.is_empty:
            raise ValueError("AOI is empty")
        to_equal_area = Transformer.from_crs("EPSG:4326", "EPSG:6933", always_xy=True)
        to_wgs84 = Transformer.from_crs("EPSG:6933", "EPSG:4326", always_xy=True)
        projected = transform_geometry(to_equal_area.transform, geometry)
        if not projected.is_valid:
            projected = projected.buffer(0)
        if projected.is_empty or not projected.is_valid:
            raise ValueError("AOI cannot be partitioned")
        min_x, min_y, max_x, max_y = projected.bounds
    except AnalysisError:
        raise
    except Exception as exc:  # noqa: BLE001 - AOI geometry libraries are optional runtime dependencies
        logger.warning("IBM Granite batch AOI partition failed (%s)", type(exc).__name__)
        raise AnalysisError("AOI besar tidak dapat dibagi menjadi potongan pemrosesan.", 422) from exc

    cell_size_m = math.sqrt(GRANITE_BATCH_TILE_AREA_KM2 * 1_000_000)
    min_col = math.floor(min_x / cell_size_m)
    max_col = math.ceil(max_x / cell_size_m)
    min_row = math.floor(min_y / cell_size_m)
    max_row = math.ceil(max_y / cell_size_m)
    candidate_count = (max_col - min_col) * (max_row - min_row)
    if candidate_count < 1 or candidate_count > MAX_GRANITE_BATCH_CANDIDATE_CELLS:
        raise AnalysisError("Cakupan AOI terlalu luas atau terlalu renggang untuk satu pekerjaan batch IBM Granite.", 413)

    prepared = prep(projected)
    chunks_dir = directory / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    chunk_count = 0
    try:
        for col in range(min_col, max_col):
            left = col * cell_size_m
            right = left + cell_size_m
            for row in range(min_row, max_row):
                bottom = row * cell_size_m
                cell = box(left, bottom, right, bottom + cell_size_m)
                if not prepared.intersects(cell):
                    continue
                part = projected.intersection(cell)
                if part.is_empty or part.area <= 1:
                    continue
                if chunk_count >= MAX_GRANITE_BATCH_TILES:
                    raise AnalysisError("AOI menghasilkan terlalu banyak potongan IBM Granite untuk satu pekerjaan.", 413)
                geographic = transform_geometry(to_wgs84.transform, part)
                if geographic.is_empty:
                    continue
                west, south, east, north = geographic.bounds
                entry = {
                    "index": chunk_count,
                    "geometry": mapping(geographic),
                    "bounds": [west, south, east, north],
                    "area_km2": round(float(part.area / 1_000_000), 6),
                }
                _atomic_json(chunks_dir / f"chunk-{chunk_count:06d}.json", entry)
                chunk_count += 1
    except AnalysisError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("IBM Granite batch grid generation failed (%s)", type(exc).__name__)
        raise AnalysisError("Grid pemrosesan AOI besar IBM Granite tidak dapat dibuat.", 422) from exc

    if chunk_count == 0:
        raise AnalysisError("AOI tidak menghasilkan potongan daratan untuk pemrosesan IBM Granite.", 422)
    state = {
        "schema": 1,
        "prediction_id": uuid.uuid4().hex,
        "created_at": time.time(),
        "original_aoi_area_ha": float(original_area_ha),
        "chunks_total": chunk_count,
        "next_chunk": 0,
        "skipped_chunks": 0,
        "valid_pixels": 0,
        "valid_area_m2": 0.0,
        "carbon_total_mg": 0.0,
        "density_area_sum": 0.0,
        "density_square_area_sum": 0.0,
        "minimum": None,
        "maximum": None,
        "images_used_max": 0,
        "density_sample": [],
        "density_sample_weights": [],
    }
    _atomic_json(directory / "state.json", state)
    return state


def _granite_batch_progress(state: dict[str, Any]) -> dict[str, Any]:
    total = max(1, int(state["chunks_total"]))
    completed = int(state["next_chunk"])
    return {
        "stage": "granite_tile_inference",
        "completed": completed,
        "total": total,
        "percent": round(min(100.0, completed / total * 100), 1),
        "message": f"Peta IBM Granite · {completed:,}/{total:,} potongan",
    }


def _granite_batch_result(
    db: Session,
    state: dict[str, Any],
    directory: Path,
    year: int,
    start_month: int,
    end_month: int,
    start_date: str,
    end_date: str,
    images_used: int,
    vis_min: float,
    vis_max: float,
    vis_palette: list[str],
    visualization_mode: str,
    started: float,
) -> dict[str, Any]:
    from app.core.config import get_settings

    prediction_id = str(state["prediction_id"])
    prediction_root = Path(get_settings().model_dir).expanduser().resolve() / "granite_biomass_predictions"
    chunk_root = prediction_root / prediction_id
    sources = []
    for index in range(int(state["chunks_total"])):
        chunk_path = directory / "chunks" / f"chunk-{index:06d}.json"
        raster_path = chunk_root / f"chunk-{index:06d}.tif"
        if not raster_path.is_file():
            continue
        try:
            chunk = json.loads(chunk_path.read_text(encoding="utf-8"))
            bounds = chunk["bounds"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        sources.append({"file": raster_path.name, "bounds": bounds})
    if not sources or int(state["valid_pixels"]) <= 0 or float(state["valid_area_m2"]) <= 0:
        raise AnalysisError("Tidak ada piksel HLS valid pada seluruh potongan AOI untuk inferensi IBM Granite.", 422)
    # Older durable jobs may have finished some tiles before the distribution
    # sample was added to their checkpoint. Recover a bounded sample from their
    # already persisted density rasters so their final chart and stretch remain
    # useful without rerunning model inference.
    if not state.get("density_sample"):
        try:
            import rasterio

            for source in sources:
                with rasterio.open(chunk_root / source["file"]) as raster:
                    _sample_granite_chunk_density(state, raster.read(1, masked=True).compressed())
        except Exception as exc:  # noqa: BLE001 - summary fallback must not invalidate a completed map
            logger.warning("IBM Granite batch density sample recovery failed (%s)", type(exc).__name__)
    manifest_path = prediction_root / f"{prediction_id}.json"
    _atomic_json(manifest_path, {"schema": 1, "prediction_id": prediction_id, "sources": sources})

    valid_area_ha = float(state["valid_area_m2"]) / 10_000
    total_carbon_tons = float(state["carbon_total_mg"])
    mean_carbon = total_carbon_tons / valid_area_ha if valid_area_ha else 0.0
    mean_square = float(state["density_square_area_sum"]) / float(state["valid_area_m2"])
    std_carbon = math.sqrt(max(0.0, mean_square - mean_carbon * mean_carbon))
    original_area_ha = float(state["original_aoi_area_ha"])
    co2_factor = float(config_service.get_analysis_defaults(db)["carbon_co2_factor"])
    minimum = float(state["minimum"])
    maximum = float(state["maximum"])
    distribution = _density_distribution(
        np.asarray(state.get("density_sample", []), dtype=np.float64),
        sampled=True,
        scale_m=MODEL_SCALE_M,
        weights=np.asarray(state.get("density_sample_weights", []), dtype=np.float64),
    )
    vis_min, vis_max = _granite_visual_range(
        visualization_mode, vis_min, vis_max, minimum, maximum, distribution["percentiles"]
    )
    tile_query = urlencode({"min": vis_min, "max": vis_max, "palette": ",".join(vis_palette)})
    tile_url = f"/api/carbon/granite-tiles/{prediction_id}/{{z}}/{{x}}/{{y}}.png?{tile_query}"
    model_meta = {
        "provider": "ibm_granite_hls",
        "target_dataset_key": TARGET_DATASET,
        "input_dataset": HLS_COLLECTION,
        "input_bands": list(MODEL_BANDS),
        "training_reference": "NASA GEDI L4A",
        "carbon_fraction": CARBON_FRACTION,
        "input_scale_m": MODEL_SCALE_M,
    }
    progress = _granite_batch_progress(state)
    estimated_statistics: dict[str, Any] = {
        "mean": round(mean_carbon, 2),
        "std_dev": round(std_carbon, 2),
        "min": round(minimum, 2),
        "max": round(maximum, 2),
        "n_pixels": int(state["valid_pixels"]),
        "percentiles": distribution["percentiles"],
    }
    if distribution["histogram"]:
        estimated_statistics["histogram"] = distribution["histogram"]
    return {
        "carbon_estimated": {
            "tile_url": tile_url,
            "statistics": estimated_statistics,
            "unit": "Mg C/ha",
            "target_pool": "aboveground_biomass_carbon",
            "vis_params": {"min": vis_min, "max": vis_max, "palette": vis_palette},
            "inference_mode": "ibm_granite_hls_pixel_map",
        },
        "carbon_reference": {
            "tile_url": None,
            "name": "GEDI L4A (sumber label pelatihan model)",
            "full_name": "NASA GEDI Level 4A; provenance pelatihan, bukan observasi referensi AOI ini",
            "resolution": 25,
            "statistics": None,
            "description": "Model memprediksi AGB dari NASA HLS L30; GEDI L4A hanya sumber label pelatihan.",
        },
        "area_info": {
            "calculation_mode": "valid_hls_pixels",
            "original_aoi_area_ha": round(original_area_ha, 2),
            "filtering_area_ha": round(valid_area_ha, 2),
            "calculation_area_ha": round(valid_area_ha, 2),
            "total_carbon_tons": round(total_carbon_tons, 2),
            "carbon_dioxide_equivalent_tons": round(total_carbon_tons * co2_factor, 2),
        },
        "model_info": {
            "model_name": MODEL_NAME,
            "algorithm": "TerraTorch pixel-wise regression",
            "version": "1",
            "calculation_mode": "clipped_aoi",
            "reference_dataset": TARGET_DATASET,
            "analysis_year": year,
            "visualization_mode": visualization_mode,
            "inference_date_range": f"{start_date} to {end_date}",
            "scale": MODEL_SCALE_M,
            "map_resolution_m": MODEL_SCALE_M,
            "images_used": int(images_used),
            "co2_conversion_factor": co2_factor,
            "gee_deployable": False,
            "statistics_available": True,
            "provider": "ibm_granite_hls",
            "carbon_fraction": CARBON_FRACTION,
            "training_reference": "NASA GEDI L4A",
            "accuracy_status": "global_zero_shot; local_field_validation_required",
            "batch_processing": True,
            "batch_progress": progress,
            "chunks_total": int(state["chunks_total"]),
            "chunks_with_valid_data": len(sources),
            "chunks_without_valid_data": int(state["skipped_chunks"]),
            "caveat_note": (
                "Estimasi eksperimental dari AGB global IBM Granite; dikonversi ke karbon dengan faktor 0,47. "
                "Belum divalidasi terhadap pengukuran lapangan Indonesia. Peta menampilkan prediksi per piksel "
                "pada grid HLS 30 m. AOI besar diproses bertahap per potongan."
            ),
            "validation_note": (
                "Estimasi eksperimental zero-shot dari model global IBM Granite. Hasil ini belum divalidasi "
                "dengan pengukuran lapangan di Indonesia; GEDI L4A adalah sumber label pelatihan, bukan "
                "validasi untuk AOI ini."
            ),
            "method_description": (
                "Komposit median NASA HLS L30 dengan band Blue, Green, Red, NIR, SWIR1, SWIR2; "
                "Fmask mengeluarkan awan, bayangan, salju, area berdekatan awan, dan air. "
                "Prediksi AGB dikalikan 0,47 untuk memperoleh Mg C/ha."
            ),
            "month_range": f"{start_month}-{end_month}",
            **model_meta,
        },
        "data_quality": {
            "valid_pixel_pct": round(min(100.0, valid_area_ha / original_area_ha * 100), 2) if original_area_ha else 0,
            "gap_filled": False,
            "images_used": int(images_used),
            "coefficient_of_variation_pct": round(std_carbon / mean_carbon * 100, 2) if mean_carbon else None,
            "model_r2": None,
            "model_rmse": None,
            "cloud_mask_technique": "HLS Fmask bits 1-5 (water/cloud/adjacency/shadow/snow excluded)",
        },
        "processing_time": round(time.perf_counter() - started, 1),
    }


def _analyze_granite_large_aoi(
    db: Session,
    data: dict[str, Any],
    aoi,
    original_area_ha: float,
    year: int,
    start_month: int,
    end_month: int,
    start_date: str,
    end_date: str,
    vis_min: float,
    vis_max: float,
    vis_palette: list[str],
    visualization_mode: str,
    paths: tuple[Path, Path, str],
    started: float,
) -> dict[str, Any]:
    import ee
    import rasterio

    job_id = data.get("_analysis_job_id")
    if not isinstance(job_id, str):
        raise AnalysisError(
            "AOI IBM Granite yang perlu dibagi menjadi beberapa raster harus dijalankan melalui antrean pekerjaan analisis.",
            413,
        )
    directory = _granite_batch_directory(job_id)
    state = _read_granite_batch_state(directory)
    if state is None:
        state = _create_granite_batch_plan(directory, aoi, original_area_ha)
    if (
        not isinstance(state.get("chunks_total"), int)
        or not isinstance(state.get("next_chunk"), int)
        or not 0 <= state["next_chunk"] <= state["chunks_total"] <= MAX_GRANITE_BATCH_TILES
    ):
        raise AnalysisError("Checkpoint pekerjaan batch IBM Granite tidak valid.", 500)
    progress = _granite_batch_progress(state)
    if callable(data.get("_granite_progress_callback")):
        data["_granite_progress_callback"](progress)

    checkpoint, config, expected_sha256 = _ensure_model_assets(paths)
    if _sha256(checkpoint).lower() != expected_sha256.lower():
        raise AnalysisError("Checkpoint IBM Granite tidak lolos verifikasi SHA-256.", 503)

    from app.core.config import get_settings

    prediction_root = Path(get_settings().model_dir).expanduser().resolve() / "granite_biomass_predictions"
    prediction_id = str(state["prediction_id"])
    chunk_raster_root = prediction_root / prediction_id
    chunk_raster_root.mkdir(parents=True, exist_ok=True)
    durable_job = False
    if os.getenv("SAVEGEO_ANALYSIS_LEASE"):
        from app.services import analysis_queue

        durable_job = analysis_queue.enabled()
    progress_callback = data.get("_granite_progress_callback")

    while state["next_chunk"] < state["chunks_total"]:
        start_index = int(state["next_chunk"])
        scan_index = start_index
        skipped_this_slice = 0
        pending: list[dict[str, Any]] = []

        with TemporaryDirectory(prefix="savegeo-granite-batch-") as temp_dir:
            work_path = Path(temp_dir)
            input_dir = work_path / "input"
            input_dir.mkdir()

            while scan_index < state["chunks_total"] and len(pending) < GRANITE_BATCH_TILES_PER_ATTEMPT:
                chunk_path = directory / "chunks" / f"chunk-{scan_index:06d}.json"
                try:
                    chunk = json.loads(chunk_path.read_text(encoding="utf-8"))
                    tile_aoi = ee.Geometry(chunk["geometry"])
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    raise AnalysisError("Data salah satu potongan AOI IBM Granite tidak dapat dibaca.", 500) from exc

                try:
                    composite, images_used = _hls_composite(tile_aoi, start_date, end_date)
                except AnalysisError as exc:
                    if exc.status_code == 422 and "Tidak ada citra NASA HLS" in str(exc):
                        skipped_this_slice += 1
                        scan_index += 1
                        continue
                    raise
                except ee.EEException as exc:
                    logger.warning("IBM Granite HLS chunk failed (%s)", type(exc).__name__)
                    raise AnalysisError("Earth Engine gagal menyiapkan salah satu potongan citra HLS.", 422) from exc

                chunk_name = f"granite_tile_{scan_index:06d}.tif"
                raster_path, _download_size = _download_hls_raster(
                    composite, tile_aoi, work_path, raster_name=chunk_name
                )
                model_input, valid = _prepare_model_raster(
                    raster_path, input_dir, input_name=chunk_name
                )
                if not valid.any():
                    skipped_this_slice += 1
                    scan_index += 1
                    continue
                pending.append({
                    "index": scan_index,
                    "chunk": chunk,
                    "source_path": raster_path,
                    "model_input": model_input,
                    "valid": valid,
                    "images_used": images_used,
                })
                scan_index += 1

            if pending:
                output_path = work_path / "granite_batch_prediction.npy"
                with _MODEL_LOCK:
                    output_entries = cast(
                        list[tuple[str, str]],
                        _run_model_inference(
                            input_dir, checkpoint, config, output_path, return_output_files=True
                        ),
                    )
                output_by_name = {
                    Path(filename).name: output_file
                    for filename, output_file in output_entries
                }
                for tile in pending:
                    input_name = tile["model_input"].name
                    output_name = output_by_name.get(input_name)
                    if output_name is None:
                        output_name = output_by_name.get(Path(input_name).name)
                    if output_name is None:
                        raise AnalysisError("TerraTorch tidak mengembalikan prediksi untuk salah satu potongan AOI.", 422)
                    output_raster = output_path.parent / output_name
                    if not output_raster.is_file():
                        raise AnalysisError("Hasil inferensi TerraTorch untuk salah satu potongan tidak ditemukan.", 422)
                    try:
                        prediction = np.load(output_raster, allow_pickle=False)
                    except (OSError, ValueError) as exc:
                        raise AnalysisError("TerraTorch menghasilkan raster prediksi yang tidak valid.", 422) from exc
                    agb = _prediction_array(prediction)
                    valid = tile["valid"] & np.isfinite(agb)
                    if agb.shape != tile["valid"].shape:
                        raise AnalysisError("Dimensi prediksi IBM Granite tidak cocok dengan potongan HLS.", 422)
                    if not valid.any():
                        skipped_this_slice += 1
                        continue
                    with rasterio.open(tile["source_path"]) as source:
                        pixel_area_m2 = _pixel_area_m2(source)
                    if not math.isfinite(pixel_area_m2) or pixel_area_m2 <= 0:
                        raise AnalysisError("Resolusi potongan HLS tidak valid untuk menghitung stok karbon.", 422)
                    carbon = np.maximum(agb[valid], 0.0) * CARBON_FRACTION
                    _sample_granite_chunk_density(state, carbon)
                    density_sum = float(np.sum(carbon, dtype=np.float64))
                    density_square_sum = float(np.sum(np.square(carbon, dtype=np.float64), dtype=np.float64))
                    pixel_count = int(carbon.size)
                    chunk_output = chunk_raster_root / f"chunk-{tile['index']:06d}.tif"
                    _persist_carbon_raster(
                        tile["source_path"], agb, valid, output_path=chunk_output
                    )
                    area_m2 = pixel_count * pixel_area_m2
                    state["valid_pixels"] = int(state["valid_pixels"]) + pixel_count
                    state["valid_area_m2"] = float(state["valid_area_m2"]) + area_m2
                    state["carbon_total_mg"] = float(state["carbon_total_mg"]) + density_sum * pixel_area_m2 / 10_000
                    state["density_area_sum"] = float(state["density_area_sum"]) + density_sum * pixel_area_m2
                    state["density_square_area_sum"] = float(state["density_square_area_sum"]) + density_square_sum * pixel_area_m2
                    chunk_min, chunk_max = float(np.min(carbon)), float(np.max(carbon))
                    state["minimum"] = chunk_min if state["minimum"] is None else min(float(state["minimum"]), chunk_min)
                    state["maximum"] = chunk_max if state["maximum"] is None else max(float(state["maximum"]), chunk_max)
                    state["images_used_max"] = max(int(state["images_used_max"]), int(tile["images_used"]))

        state["next_chunk"] = scan_index
        state["skipped_chunks"] = int(state["skipped_chunks"]) + skipped_this_slice
        _atomic_json(directory / "state.json", state)
        progress = _granite_batch_progress(state)
        if callable(progress_callback):
            progress_callback(progress)

        if state["next_chunk"] < state["chunks_total"] and durable_job:
            return {"_granite_batch_pending": True, "progress": progress}

    return _granite_batch_result(
        db,
        state,
        directory,
        year,
        start_month,
        end_month,
        start_date,
        end_date,
        int(state["images_used_max"]),
        vis_min,
        vis_max,
        vis_palette,
        visualization_mode,
        started,
    )


def analyze_granite_biomass(db: Session, data: dict[str, Any]) -> dict[str, Any]:
    if "aoi" not in data:
        raise AnalysisError("Missing required field: aoi", 400)
    try:
        aoi = create_geometry_from_payload(data["aoi"])
        original_area_ha = geometry_area_ha(aoi)
    except (ValueError, TypeError) as exc:
        raise AnalysisError(str(exc), 400) from exc
    if not math.isfinite(original_area_ha) or original_area_ha <= 0:
        raise AnalysisError("AOI harus memiliki luas lebih dari nol.", 400)
    year, start_month, end_month, start_date, end_date = _analysis_period(data)
    visualization_mode = str(data.get("auto_vis_mode") or "p2_98").lower()
    if visualization_mode not in {"admin", "p2_98", "p5_95", "min_max"}:
        visualization_mode = "p2_98"
    vis_min = float(data.get("vis_min", 0))
    vis_max = float(data.get("vis_max", 200))
    if not math.isfinite(vis_min) or not math.isfinite(vis_max):
        raise AnalysisError("Rentang warna peta harus berupa angka yang valid.", 400)
    requested_palette = data.get("vis_palette")
    vis_palette = (
        list(requested_palette)
        if isinstance(requested_palette, list) and requested_palette
        else list(GRANITE_DEFAULT_PALETTE)
    )
    if not 2 <= len(vis_palette) <= 12 or any(
        not isinstance(color, str)
        or len(color.strip().lstrip("#")) != 6
        or any(char not in "0123456789abcdefABCDEF" for char in color.strip().lstrip("#"))
        for color in vis_palette
    ):
        raise AnalysisError("Palet warna peta tidak valid.", 400)
    vis_palette = [f"#{color.strip().lstrip('#')}" for color in vis_palette]
    if vis_max <= vis_min:
        vis_max = vis_min + 1

    paths = granite_biomass_paths()
    if paths is None:
        # Fail before making Earth Engine collection/export requests. A partial
        # optional runtime must not spend provider quota before failing locally.
        raise AnalysisError("Model IBM Granite belum diaktifkan atau runtime/checkpoint belum lengkap di server.", 503)
    started = time.perf_counter()
    if _granite_requires_batch(aoi, original_area_ha):
        return _analyze_granite_large_aoi(
            db,
            data,
            aoi,
            original_area_ha,
            year,
            start_month,
            end_month,
            start_date,
            end_date,
            vis_min,
            vis_max,
            vis_palette,
            visualization_mode,
            paths,
            started,
        )
    import ee

    try:
        composite, images_used = _hls_composite(aoi, start_date, end_date)
    except AnalysisError:
        raise
    except ee.EEException as exc:
        logger.warning("IBM Granite HLS collection failed (%s)", type(exc).__name__)
        raise AnalysisError("Earth Engine gagal membaca NASA HLS untuk AOI atau periode ini.", 422) from exc

    with TemporaryDirectory(prefix="savegeo-granite-") as workdir:
        work_path = Path(workdir)
        raster_path, _download_size = _download_hls_raster(composite, aoi, work_path)
        input_dir = work_path / "input"
        input_dir.mkdir()
        model_input, valid = _prepare_model_raster(raster_path, input_dir)
        if not valid.any():
            raise AnalysisError("Tidak ada piksel daratan HLS yang valid setelah penyaringan awan dan kualitas.", 422)
        if int(valid.sum()) > MAX_RASTER_PIXELS:
            raise AnalysisError("AOI menghasilkan terlalu banyak piksel untuk inferensi IBM Granite.", 413)

        checkpoint, config, expected_sha256 = _ensure_model_assets(paths)
        if _sha256(checkpoint).lower() != expected_sha256.lower():
            raise AnalysisError("Checkpoint IBM Granite tidak lolos verifikasi SHA-256.", 503)
        output_path = work_path / "granite_prediction.npy"
        with _MODEL_LOCK:
            filenames = _run_model_inference(input_dir, checkpoint, config, output_path)
        if len(filenames) != 1 or not output_path.is_file():
            raise AnalysisError("TerraTorch tidak mengembalikan tepat satu hasil untuk AOI.", 422)
        returned_name = Path(str(filenames[0])).name
        if returned_name and returned_name != model_input.name:
            logger.warning("TerraTorch returned unexpected input filename for IBM Granite inference")
        try:
            prediction = np.load(output_path, allow_pickle=False)
        except (OSError, ValueError) as exc:
            raise AnalysisError("TerraTorch menghasilkan keluaran raster yang tidak valid.", 422) from exc
        agb = _prediction_array(prediction)

        import rasterio

        with rasterio.open(raster_path) as source:
            if agb.shape != (source.height, source.width):
                raise AnalysisError("Dimensi hasil IBM Granite tidak cocok dengan grid HLS sumber.", 422)
            pixel_area_m2 = _pixel_area_m2(source)
            if not math.isfinite(pixel_area_m2) or pixel_area_m2 <= 0:
                raise AnalysisError("Resolusi raster HLS tidak valid untuk menghitung stok karbon.", 422)

        valid &= np.isfinite(agb)
        if not valid.any():
            raise AnalysisError("IBM Granite tidak menghasilkan nilai biomassa valid pada AOI.", 422)
        # The configured model head is ReLU; clipping tiny negative numerical
        # values preserves its non-negative AGB definition.
        carbon = np.maximum(agb[valid], 0.0) * CARBON_FRACTION
        mean_carbon = float(np.mean(carbon, dtype=np.float64))
        std_carbon = float(np.std(carbon, dtype=np.float64))
        min_carbon = float(np.min(carbon))
        max_carbon = float(np.max(carbon))
        valid_pixels = int(carbon.size)
        distribution = _density_distribution(carbon, sampled=False, scale_m=MODEL_SCALE_M)
        vis_min, vis_max = _granite_visual_range(
            visualization_mode,
            vis_min,
            vis_max,
            min_carbon,
            max_carbon,
            distribution["percentiles"],
        )
        valid_area_ha = valid_pixels * pixel_area_m2 / 10_000
        prediction_id = _persist_carbon_raster(raster_path, agb, valid)

    analysis_defaults = config_service.get_analysis_defaults(db)
    co2_factor = float(analysis_defaults["carbon_co2_factor"])
    total_carbon_tons = mean_carbon * valid_area_ha
    from urllib.parse import urlencode

    tile_query = urlencode({"min": vis_min, "max": vis_max, "palette": ",".join(vis_palette)})
    tile_url = (
        f"/api/carbon/granite-tiles/{prediction_id}/{{z}}/{{x}}/{{y}}.png?{tile_query}"
    )
    model_meta = {
        "provider": "ibm_granite_hls",
        "target_dataset_key": TARGET_DATASET,
        "input_dataset": HLS_COLLECTION,
        "input_bands": list(MODEL_BANDS),
        "training_reference": "NASA GEDI L4A",
        "carbon_fraction": CARBON_FRACTION,
        "input_scale_m": MODEL_SCALE_M,
    }
    estimated_statistics: dict[str, Any] = {
        "mean": round(mean_carbon, 2),
        "std_dev": round(std_carbon, 2),
        "min": round(min_carbon, 2),
        "max": round(max_carbon, 2),
        "n_pixels": valid_pixels,
        "histogram": distribution["histogram"],
        "percentiles": distribution["percentiles"],
    }
    return {
        "carbon_estimated": {
            "tile_url": tile_url,
            "statistics": estimated_statistics,
            "unit": "Mg C/ha",
            "target_pool": "aboveground_biomass_carbon",
            "vis_params": {"min": vis_min, "max": vis_max, "palette": vis_palette},
            "inference_mode": "ibm_granite_hls_pixel_map",
        },
        "carbon_reference": {
            "tile_url": None,
            "name": "GEDI L4A (sumber label pelatihan model)",
            "full_name": "NASA GEDI Level 4A; provenance pelatihan, bukan observasi referensi AOI ini",
            "resolution": 25,
            "statistics": None,
            "description": "Model memprediksi AGB dari NASA HLS L30; GEDI L4A hanya sumber label pelatihan.",
        },
        "area_info": {
            "calculation_mode": "valid_hls_pixels",
            "original_aoi_area_ha": round(original_area_ha, 2),
            "filtering_area_ha": round(valid_area_ha, 2),
            "calculation_area_ha": round(valid_area_ha, 2),
            "total_carbon_tons": round(total_carbon_tons, 2),
            "carbon_dioxide_equivalent_tons": round(total_carbon_tons * co2_factor, 2),
        },
        "model_info": {
            "model_name": MODEL_NAME,
            "algorithm": "TerraTorch pixel-wise regression",
            "version": "1",
            "calculation_mode": "clipped_aoi",
            "reference_dataset": TARGET_DATASET,
            "analysis_year": year,
            "visualization_mode": visualization_mode,
            "inference_date_range": f"{start_date} to {end_date}",
            "scale": MODEL_SCALE_M,
            "map_resolution_m": MODEL_SCALE_M,
            "images_used": images_used,
            "co2_conversion_factor": co2_factor,
            "gee_deployable": False,
            "statistics_available": True,
            "provider": "ibm_granite_hls",
            "carbon_fraction": CARBON_FRACTION,
            "training_reference": "NASA GEDI L4A",
            "accuracy_status": "global_zero_shot; local_field_validation_required",
            "caveat_note": (
                "Estimasi eksperimental dari AGB global IBM Granite; dikonversi ke karbon dengan faktor 0,47. "
                "Belum divalidasi terhadap pengukuran lapangan Indonesia. Peta menampilkan prediksi per piksel "
                "pada grid HLS 30 m."
            ),
            "validation_note": (
                "Estimasi eksperimental zero-shot dari model global IBM Granite. Hasil ini belum divalidasi "
                "dengan pengukuran lapangan di Indonesia; GEDI L4A adalah sumber label pelatihan, bukan "
                "validasi untuk AOI ini."
            ),
            "method_description": (
                "Komposit median NASA HLS L30 dengan band Blue, Green, Red, NIR, SWIR1, SWIR2; "
                "Fmask mengeluarkan awan, bayangan, salju, area berdekatan awan, dan air. "
                "Prediksi AGB dikalikan 0,47 untuk memperoleh Mg C/ha."
            ),
            "month_range": f"{start_month}-{end_month}",
            **model_meta,
        },
        "data_quality": {
            "valid_pixel_pct": round(min(100.0, valid_area_ha / original_area_ha * 100), 2),
            "gap_filled": False,
            "images_used": images_used,
            "coefficient_of_variation_pct": round(std_carbon / mean_carbon * 100, 2) if mean_carbon else None,
            "model_r2": None,
            "model_rmse": None,
            "cloud_mask_technique": "HLS Fmask bits 1-5 (water/cloud/adjacency/shadow/snow excluded)",
        },
        "processing_time": round(time.perf_counter() - started, 1),
    }
