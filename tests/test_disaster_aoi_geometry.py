"""OBS-20: a disaster AOI must be an area (Polygon or MultiPolygon)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.routes.admin_disaster import AoiCreateRequest

SQUARE = [[[110.0, -7.0], [110.1, -7.0], [110.1, -7.1], [110.0, -7.1], [110.0, -7.0]]]


@pytest.mark.parametrize(
    "geojson",
    [
        {"type": "Polygon", "coordinates": SQUARE},
        {"type": "MultiPolygon", "coordinates": [SQUARE]},
        {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": SQUARE}},
        {"type": "Feature", "properties": None, "geometry": {"type": "MultiPolygon", "coordinates": [SQUARE]}},
    ],
)
def test_polygon_aois_are_accepted(geojson):
    assert AoiCreateRequest(geojson=geojson).geojson == geojson


@pytest.mark.parametrize(
    "geojson",
    [
        {"type": "Point", "coordinates": [110.0, -7.0]},
        {"type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": [110.0, -7.0]}},
        {"type": "LineString", "coordinates": [[110.0, -7.0], [110.1, -7.1]]},
        {"type": "MultiPoint", "coordinates": [[110.0, -7.0]]},
        {"type": "FeatureCollection", "features": []},
        {"type": "GeometryCollection", "geometries": []},
        {"type": "Feature", "properties": {}, "geometry": None},
        {"type": "Polygon", "coordinates": []},
        {"type": "Polygon", "coordinates": [[[110.0, -7.0], [110.1, -7.0], [110.0, -7.0]]]},
        {"type": "Polygon", "coordinates": [[["a", "b"], [1, 2], [3, 4], ["a", "b"]]]},
        {"coordinates": SQUARE},
    ],
)
def test_non_area_aois_are_rejected(geojson):
    with pytest.raises(ValidationError, match="Polygon"):
        AoiCreateRequest(geojson=geojson)


def test_route_answers_422_with_a_clear_message():
    app = FastAPI()

    @app.post("/aoi")
    def create(payload: AoiCreateRequest):
        return payload.geojson

    response = TestClient(app).post("/aoi", json={"geojson": {"type": "Point", "coordinates": [110, -7]}})
    assert response.status_code == 422
    assert "Polygon" in response.text
