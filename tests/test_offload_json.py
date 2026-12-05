"""Large route results are encoded off the event loop (finding T-3)."""
from __future__ import annotations

import asyncio
import datetime as dt
import time

import httpx
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from starlette.responses import JSONResponse, PlainTextResponse

from app.core.offload import encode_json, offload_json


def test_bytes_match_fastapis_json_response():
    content = {"name": "Semarang ü", "when": dt.datetime(2026, 12, 5, 8, 0, tzinfo=dt.UTC), "values": [1, 2.5, None],
               "nested": {"ok": True}}
    assert encode_json(content) == JSONResponse(jsonable_encoder(content)).body


def _app():
    app = FastAPI()
    big = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"id": i}, "geometry": {"type": "Polygon", "coordinates": [[[110.0 + j * 1e-5, -7.0] for j in range(400)]]}}
        for i in range(400)]}

    @app.post("/heavy")
    @offload_json
    async def heavy(request: Request):
        return big

    @app.get("/passthrough")
    @offload_json
    async def passthrough():
        return PlainTextResponse("as is", status_code=207)

    @app.get("/live")
    async def live():
        return {"status": "ok"}

    return app, big


def test_route_signature_and_dependencies_still_work():
    app, big = _app()

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            heavy = await client.post("/heavy")
            passthrough = await client.get("/passthrough")
            return heavy, passthrough

    heavy, passthrough = asyncio.run(run())
    assert heavy.status_code == 200 and heavy.headers["content-type"] == "application/json"
    assert heavy.json() == big
    assert passthrough.status_code == 207 and passthrough.text == "as is"


def test_light_requests_are_served_while_a_large_result_is_encoded():
    app, _ = _app()

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
            finished = {}

            async def timed(name, call):
                await call
                finished[name] = time.perf_counter()

            heavy = asyncio.create_task(timed("heavy", client.post("/heavy")))
            await asyncio.sleep(0)  # let the heavy request start encoding
            await asyncio.gather(*(timed(f"live{i}", client.get("/live")) for i in range(5)))
            await heavy
            return finished

    finished = asyncio.run(run())
    assert all(finished[f"live{i}"] < finished["heavy"] for i in range(5)), finished


def test_every_heavy_route_is_decorated():
    from app.api.routes import carbon, disaster, imagery, landcover, timeseries, utils, vegetation

    routes = [utils.convert_shp, disaster.load_fire_multi_source, disaster.load_fire_big_boundaries, carbon.analyze_carbon,
              carbon.analyze_carbon_local, landcover.analyze_landcover, vegetation.analyze_vegetation,
              timeseries.analyze_timeseries, imagery.imagery_scenes]
    assert all(getattr(route, "__wrapped__", None) is not None for route in routes)


def _shapefile_zip(name="kebun", label="Desa Ü"):
    import io
    import zipfile

    import shapefile

    buffers = {key: io.BytesIO() for key in ("shp", "shx", "dbf")}
    writer = shapefile.Writer(shp=buffers["shp"], shx=buffers["shx"], dbf=buffers["dbf"], shapeType=shapefile.POLYGON)
    writer.field("label", "C")
    writer.poly([[[110.0, -7.0], [110.0, -6.9], [110.1, -6.9], [110.0, -7.0]]])
    writer.record(label)
    writer.close()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zf:
        for key, buffer in buffers.items():
            zf.writestr(f"{name}.{key}", buffer.getvalue())
    return archive.getvalue()


def test_shapefile_result_is_passed_through_from_the_subprocess(monkeypatch):
    from fastapi.testclient import TestClient

    from app.api.routes import utils

    parsed = []
    original_loads = utils.json.loads
    monkeypatch.setattr(utils.json, "loads", lambda *a, **k: parsed.append(1) or original_loads(*a, **k))
    app = FastAPI()
    app.include_router(utils.router)
    for dependency in utils.router.dependencies:
        app.dependency_overrides[dependency.dependency] = lambda: None
    response = TestClient(app).post("/utils/convert_shp", files={"file": ("upload.zip", _shapefile_zip(), "application/zip")})
    parsed_by_route = len(parsed)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "kebun" and body["feature_count"] == 1
    assert body["geojson"]["features"][0]["properties"]["label"] == "Desa Ü"
    assert parsed_by_route == 0, "the route must not parse the subprocess result"
