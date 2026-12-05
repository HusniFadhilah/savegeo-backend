"""Vegetation endpoints.

`/api/vegetation/catalog` is static (no GEE) and safe even if Earth Engine is down —
per the legacy registry's own docstring. `/api/analyze/vegetation*` are GEE-dependent
and gated behind `require_ee`. Ported from backend/app.py.
"""
from __future__ import annotations

from starlette.concurrency import run_in_threadpool

import logging

import ee
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.core.offload import offload_json
from app.api.deps import require_ee
from app.core.security import get_current_app_viewer
from app.core.bounded_json import read_typed_json_object
from app.core.viewer_features import require_feature
from app.db.session import get_db
from app.registries.satellite_provider_registry import DEFAULT_SATELLITE
from app.registries.vegetation_index_registry import get_catalog_payload
from app.repositories.satellite_provider_repo import list_satellites
from app.schemas.analysis_jobs import AnalysisPayload
from app.services import vegetation_service
from app.services.gee_common import CLOUD_MASK_TECHNIQUE_INFO, DEFAULT_CLOUD_MASK_TECHNIQUE, AnalysisError, public_analysis_error

router = APIRouter(tags=["vegetation"], dependencies=[Depends(require_feature("app.feature.vegetation_indices"))])
logger = logging.getLogger(__name__)


@router.get("/vegetation/catalog")
def vegetation_catalog():
    return get_catalog_payload()


@router.get("/vegetation/satellites")
def vegetation_satellites(db: Session = Depends(get_db)):
    """Catalog of selectable satellite imagery providers - resolution/revisit/
    spec metadata for the frontend's satellite picker. GEE collection ids stay
    hardcoded (algorithmic); display metadata + is_active come from the
    `satellite_providers` DB overlay when present (see satellite_provider_repo.py),
    falling back to the static registry otherwise - no DB dependency to boot."""
    return {"satellites": list_satellites(db), "default": DEFAULT_SATELLITE}


@router.get("/vegetation/cloud-mask-techniques")
def vegetation_cloud_mask_techniques():
    """Static (no GEE) catalog of selectable Sentinel-2 cloud-masking
    techniques (SCL/QA60/s2cloudless) - see gee_common.build_s2_cloud_masked_collection."""
    return {"techniques": CLOUD_MASK_TECHNIQUE_INFO, "default": DEFAULT_CLOUD_MASK_TECHNIQUE}


@router.post("/analyze/vegetation", dependencies=[Depends(get_current_app_viewer), Depends(require_ee)])
@offload_json
async def analyze_vegetation(request: Request, db: Session = Depends(get_db)):
    data = await read_typed_json_object(request, AnalysisPayload)
    try:
        return await run_in_threadpool(vegetation_service.analyze_vegetation, db, data)
    except AnalysisError as e:
        raise HTTPException(status_code=e.status_code, detail=public_analysis_error(e))
    except ee.EEException:
        # Malformed AOI / geometry input reaching Earth Engine (e.g. a bad
        # GeoJSON shape from the client) is a client error, not a server fault -
        # EEException is not a ValueError subclass so it needs its own branch,
        # otherwise it falls through to the generic 500 handler below.
        raise HTTPException(status_code=400, detail="Earth Engine rejected the analysis parameters")
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid analysis parameters") from e
    except Exception as e:  # noqa: BLE001
        logger.error("Vegetation analysis error (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Analysis failed. Please try again")


@router.post("/analyze/vegetation/compare", dependencies=[Depends(get_current_app_viewer), Depends(require_ee)])
@offload_json
async def analyze_vegetation_compare(request: Request, db: Session = Depends(get_db)):
    data = await read_typed_json_object(request, AnalysisPayload)
    try:
        return await run_in_threadpool(vegetation_service.analyze_vegetation_compare, db, data)
    except AnalysisError as e:
        raise HTTPException(status_code=e.status_code, detail=public_analysis_error(e))
    except ee.EEException:
        # Malformed AOI / geometry input reaching Earth Engine (e.g. a bad
        # GeoJSON shape from the client) is a client error, not a server fault -
        # EEException is not a ValueError subclass so it needs its own branch,
        # otherwise it falls through to the generic 500 handler below.
        raise HTTPException(status_code=400, detail="Earth Engine rejected the analysis parameters")
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid analysis parameters") from e
    except Exception as e:  # noqa: BLE001
        logger.error("Vegetation compare error (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Analysis failed. Please try again")


@router.post("/analyze/vegetation/change-hotspots", dependencies=[Depends(get_current_app_viewer), Depends(require_ee)])
@offload_json
async def analyze_vegetation_change_hotspots(request: Request, db: Session = Depends(get_db)):
    """Ranked, vectorized vegetation-index change polygons (P0 hotspot detection,
    SaveGeo Assistant's `find_hotspots(metric="vegetation_change")`) - see
    vegetation_service.analyze_vegetation_change_hotspots for the full contract."""
    data = await read_typed_json_object(request, AnalysisPayload)
    try:
        return await run_in_threadpool(vegetation_service.analyze_vegetation_change_hotspots, db, data)
    except AnalysisError as e:
        raise HTTPException(status_code=e.status_code, detail=public_analysis_error(e))
    except ee.EEException:
        raise HTTPException(status_code=400, detail="Earth Engine rejected the analysis parameters")
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid analysis parameters") from e
    except Exception as e:  # noqa: BLE001
        logger.error("Vegetation change hotspot error (%s)", type(e).__name__)
        raise HTTPException(status_code=500, detail="Analysis failed. Please try again")
