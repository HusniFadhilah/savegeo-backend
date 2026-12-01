"""Regression: SamGeo GeoTIFF upload was always rejected because the route compared a
Starlette UploadFile (what ``request.form()`` returns) with FastAPI's subclass."""
from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.routes import imagery
from app.core.security import get_current_app_viewer
from app.core.viewer_features import require_feature
from app.db.models.admin_user import AdminUser


def _client(monkeypatch, tmp_path, captured):
    app = FastAPI()
    app.include_router(imagery.router)
    app.dependency_overrides[get_current_app_viewer] = lambda: AdminUser(id=7, username="uji")
    for dependency in imagery.router.dependencies:
        app.dependency_overrides[dependency.dependency] = lambda: None
    monkeypatch.setattr(imagery, "get_settings", lambda: SimpleNamespace(disaster_raster_path=tmp_path))

    def fake_start(data, owner="x"):
        captured.update(data=data, owner=owner)
        return {"job_id": "00000000-0000-0000-0000-000000000001", "status": "running"}

    monkeypatch.setattr(imagery.samgeo_service, "start_job", fake_start)
    return TestClient(app)


def test_geotiff_upload_reaches_the_job_service(monkeypatch, tmp_path):
    captured: dict = {}
    client = _client(monkeypatch, tmp_path, captured)
    payload = {"aoi": {"type": "Polygon", "coordinates": [[[110.4, -7.05], [110.402, -7.05], [110.402, -7.048],
                                                            [110.4, -7.048], [110.4, -7.05]]]}, "mode": "automatic"}
    response = client.post("/imagery/samgeo/jobs", files={"file": ("uji.tif", b"II*\x00fake", "image/tiff")},
                           data={"payload": json.dumps(payload)})
    assert response.status_code == 202, response.text
    assert captured["data"]["_uploaded_local_file"] is True
    assert captured["data"]["cleanup_local_file"] is True
    assert captured["owner"] == "admin:7"
    assert list(tmp_path.glob("samgeo_uploads/*.tif"))

