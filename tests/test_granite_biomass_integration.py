"""The optional Granite model stays isolated and undiscoverable until configured."""
from pathlib import Path
import pytest

from app.api.routes import models as model_routes
from app.core.config import Settings
from app.registries import granite_biomass_registry as registry
from app.services import carbon_service
from app.services import granite_biomass_service
from app.services.gee_common import AnalysisError


class Query:
    def filter(self, *_conditions):
        return self

    def filter_by(self, **_kwargs):
        return self

    def order_by(self, *_columns):
        return self

    def offset(self, _value):
        return self

    def limit(self, _value):
        return self

    def all(self):
        return []


class EmptyDB:
    def query(self, *_args):
        return Query()


def test_granite_model_is_hidden_until_all_runtime_inputs_are_configured(tmp_path, monkeypatch):
    assert registry.granite_biomass_model(Settings(ibm_granite_biomass_enabled=False)) is None

    checkpoint = tmp_path / "biomass_model.ckpt"
    config = tmp_path / "config.yaml"
    checkpoint.write_bytes(b"test checkpoint")
    config.write_text("model: {}\n", encoding="utf-8")
    settings = Settings(
        ibm_granite_biomass_enabled=True,
        ibm_granite_biomass_checkpoint_path=str(checkpoint),
        ibm_granite_biomass_config_path=str(config),
        ibm_granite_biomass_checkpoint_sha256="a" * 64,
    )
    monkeypatch.setattr(registry, "_runtime_has_granite", lambda _python: True)

    model = registry.granite_biomass_model(settings)
    assert model is not None
    assert model["metadata_json"]["provider"] == "ibm_granite_hls"
    assert model["metadata_json"]["gee_deployable"] is False
    assert model["metadata_json"]["compatible_reference_datasets"] == ["GEDI_L4A_MONTHLY"]


def test_granite_model_listing_obeys_dataset_and_gee_filters(monkeypatch):
    from app.services import model_catalog_service

    granite = {
        "name": registry.MODEL_NAME,
        "metadata_json": {
            "provider": "ibm_granite_hls",
            "gee_deployable": False,
            "compatible_reference_datasets": [registry.TARGET_DATASET],
        },
    }
    monkeypatch.setattr(model_catalog_service, "granite_biomass_model", lambda: granite)
    monkeypatch.setattr(model_catalog_service, "builtin_carbon_models", lambda *_args, **_kwargs: [])

    listed = model_routes.models_list(
        model_type="carbon", target_dataset=registry.TARGET_DATASET, gee_deployable=False, db=EmptyDB(), offset=0, limit=100
    )
    assert [item["name"] for item in listed["models"]] == [registry.MODEL_NAME]
    excluded = model_routes.models_list(
        model_type="carbon", target_dataset="GEDI_L4B_STACK", gee_deployable=False, db=EmptyDB(), offset=0, limit=100
    )
    assert excluded["count"] == 0
    gee_only = model_routes.models_list(
        model_type="carbon", target_dataset=registry.TARGET_DATASET, gee_deployable=True, db=EmptyDB(), offset=0, limit=100
    )
    assert gee_only["count"] == 0


def test_active_model_compatibility_uses_registered_carbon_models(monkeypatch):
    model = {
        "name": registry.MODEL_NAME,
        "metadata_json": {"compatible_reference_datasets": [registry.TARGET_DATASET]},
    }
    monkeypatch.setattr(carbon_service, "list_carbon_models", lambda _db: [model])
    assert carbon_service.active_carbon_model_compatibility(EmptyDB()) == {
        registry.TARGET_DATASET: [registry.MODEL_NAME]
    }


def test_granite_uses_its_dedicated_carbon_local_pipeline(monkeypatch):
    expected = {"inference_mode": "ibm_granite_hls_pixel_map"}
    monkeypatch.setattr(granite_biomass_service, "analyze_granite_biomass", lambda _db, _data: expected)
    result = carbon_service.analyze_carbon_local(
        EmptyDB(), {"model_name": registry.MODEL_NAME, "aoi": {}}
    )
    assert result is expected


def test_granite_prediction_raster_serves_cached_density_tiles(tmp_path, monkeypatch):
    from io import BytesIO

    import numpy as np
    import rasterio
    from PIL import Image
    from rasterio.transform import from_bounds

    from app.core.config import Settings
    from app.providers.local_raster_provider import render_granite_prediction_tile

    settings = Settings(
        model_dir=str(tmp_path / "saved-models"),
        carbon_tile_cache_dir=str(tmp_path / "tile-cache"),
    )
    monkeypatch.setattr("app.core.config.get_settings", lambda: settings)
    source_path = tmp_path / "granite-source.tif"
    agb = np.linspace(0, 100, 64 * 64, dtype=np.float32).reshape((64, 64))
    valid = np.ones((64, 64), dtype=bool)
    with rasterio.open(
        source_path,
        "w",
        driver="GTiff",
        width=64,
        height=64,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_bounds(110, -8, 112, -6, 64, 64),
    ) as source:
        source.write(np.ones((64, 64), dtype=np.float32), 1)

    prediction_id = granite_biomass_service._persist_carbon_raster(source_path, agb, valid)
    saved_path = granite_biomass_service.granite_prediction_path(prediction_id)
    with rasterio.open(saved_path) as saved:
        density = saved.read(1, masked=True)
        assert saved.count == 1
        assert saved.res == pytest.approx((0.03125, 0.03125))
        assert float(density.min()) == pytest.approx(0)
        assert float(density.max()) == pytest.approx(47)
        assert saved.overviews(1)

    tile = render_granite_prediction_tile(
        prediction_id,
        z=7,
        x=103,
        y=66,
        vis_min=0,
        vis_max=47,
        vis_palette=["440154", "fde725"],
    )
    assert tile and tile.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(BytesIO(tile)) as image:
        assert image.mode == "RGBA"
        assert image.getchannel("A").getextrema()[1] > 0
    assert render_granite_prediction_tile(
        prediction_id,
        z=7,
        x=103,
        y=66,
        vis_min=0,
        vis_max=47,
        vis_palette=["440154", "fde725"],
    ) == tile


def test_granite_period_and_prediction_output_validation():
    year, first_month, last_month, start, end = granite_biomass_service._analysis_period(
        {"year": 2025, "start_month": 2, "end_month": 4}
    )
    assert (year, first_month, last_month, start, end) == (2025, 2, 4, "2025-02-01", "2025-05-01")
    with pytest.raises(AnalysisError) as exc_info:
        granite_biomass_service._analysis_period({"year": 2025, "start_month": 5, "end_month": 4})
    assert getattr(exc_info.value, "status_code", None) == 400

    import numpy as np

    result = granite_biomass_service._prediction_array(np.ones((1, 1, 4, 5), dtype=np.float32))
    assert result.shape == (4, 5)


def test_granite_routes_large_aoi_to_queued_batches(monkeypatch):
    aoi = object()
    monkeypatch.setattr(granite_biomass_service, "geometry_area_ha", lambda _aoi: pytest.fail("large AOI needs no envelope lookup"))

    assert granite_biomass_service._granite_requires_batch(
        aoi, granite_biomass_service.GRANITE_SINGLE_RASTER_AREA_LIMIT_HA + 1
    )


def test_granite_batches_small_but_wide_aoi_envelopes(monkeypatch):
    class Geometry:
        def bounds(self, **_kwargs):
            return self

    aoi = Geometry()
    # 25,000 ha at 30 m covers about 278,000 pixels, above the safe single-raster budget.
    monkeypatch.setattr(granite_biomass_service, "geometry_area_ha", lambda _aoi: 25_000)

    assert granite_biomass_service._granite_requires_batch(aoi, 100)


def test_granite_keeps_compact_small_aoi_on_single_raster(monkeypatch):
    class Geometry:
        def bounds(self, **_kwargs):
            return self

    monkeypatch.setattr(granite_biomass_service, "geometry_area_ha", lambda _aoi: 100)

    assert not granite_biomass_service._granite_requires_batch(Geometry(), 50)


def test_incomplete_granite_runtime_fails_before_earth_engine_export(monkeypatch):
    monkeypatch.setattr(granite_biomass_service, "create_geometry_from_payload", lambda _aoi: object())
    monkeypatch.setattr(granite_biomass_service, "geometry_area_ha", lambda _aoi: 0.04)
    monkeypatch.setattr(granite_biomass_service, "granite_biomass_paths", lambda: None)
    monkeypatch.setattr(
        granite_biomass_service,
        "_hls_composite",
        lambda *_args: pytest.fail("Earth Engine export must not start when the local runtime is incomplete"),
    )

    with pytest.raises(AnalysisError, match="runtime/checkpoint belum lengkap"):
        granite_biomass_service.analyze_granite_biomass(
            EmptyDB(),
            {"aoi": {"west": 110.4, "south": -7.1, "east": 110.5, "north": -7.0}, "year": 2024},
        )


def test_granite_runtime_readiness_imports_the_actual_worker_entrypoint(monkeypatch):
    from types import SimpleNamespace
    import subprocess

    calls = []
    registry._runtime_has_granite.cache_clear()

    def incomplete_runtime(command, **kwargs):
        calls.append((command, kwargs))
        raise subprocess.CalledProcessError(1, command, stderr="ModuleNotFoundError")

    monkeypatch.setattr(registry.subprocess, "run", incomplete_runtime)
    assert registry._runtime_has_granite("granite-python") is False
    command, kwargs = calls[0]
    assert command[0] == "granite-python"
    assert "LightningInferenceModel" in command[2]
    assert kwargs["timeout"] == 60
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert "DATABASE_URL" not in kwargs["env"]

    registry._runtime_has_granite.cache_clear()
    monkeypatch.setattr(
        registry.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(stdout="ready\n"),
    )
    assert registry._runtime_has_granite("granite-python") is True
    registry._runtime_has_granite.cache_clear()


def test_granite_inference_uses_isolated_runtime_and_validates_worker_response(tmp_path, monkeypatch):
    from types import SimpleNamespace

    input_dir = tmp_path / "input"
    checkpoint = tmp_path / "model.ckpt"
    config = tmp_path / "config.yaml"
    output = tmp_path / "prediction.npy"
    monkeypatch.setenv("GRANITE_PYTHON", "/opt/granite/bin/python")
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        Path(command[6]).write_text('{"filenames":["hls_l30_aoi.tif"]}', encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(granite_biomass_service.subprocess, "run", fake_run)
    assert granite_biomass_service._run_model_inference(input_dir, checkpoint, config, output) == [
        "hls_l30_aoi.tif"
    ]
    command, options = calls[0]
    assert command[0] == "/opt/granite/bin/python"
    assert Path(command[1]).name == "granite_worker.py"
    assert command[2:7] == [
        str(input_dir),
        str(checkpoint),
        str(config),
        str(output),
        str(output.with_suffix(".json")),
    ]
    assert options["timeout"] == 900
    assert options["check"] is False
    assert options["stdin"] is granite_biomass_service.subprocess.DEVNULL
    assert options["cwd"] == str(output.parent)
    assert "DATABASE_URL" not in options["env"]
    assert options["env"]["HF_HUB_DISABLE_TELEMETRY"] == "1"


def test_granite_input_raster_preserves_ibm_band_order_and_valid_mask(tmp_path):
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin

    source_path = tmp_path / "hls.tif"
    prediction_dir = tmp_path / "predict"
    prediction_dir.mkdir()
    profile = {
        "driver": "GTiff",
        "width": 3,
        "height": 2,
        "count": 7,
        "dtype": "int16",
        "crs": "EPSG:32648",
        "transform": from_origin(500000, 1000000, 30, 30),
    }
    with rasterio.open(source_path, "w", **profile) as raster:
        for band in range(1, 7):
            raster.write(np.full((2, 3), band * 100, dtype=np.int16), band)
        raster.write(np.array([[1, 0, 1], [0, 1, 1]], dtype=np.int16), 7)

    model_path, valid = granite_biomass_service._prepare_model_raster(source_path, prediction_dir)
    with rasterio.open(model_path) as raster:
        assert raster.count == 11
        assert np.all(raster.read(1) == 0)
        assert [int(raster.read(band)[0, 0]) for band in range(2, 8)] == [100, 200, 300, 400, 500, 600]
        assert all(np.all(raster.read(band) == 0) for band in range(8, 12))
    assert valid.tolist() == [[True, False, True], [False, True, True]]
