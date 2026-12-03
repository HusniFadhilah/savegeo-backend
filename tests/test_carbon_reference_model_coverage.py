from app.registries.carbon_dataset_registry import (
    _LOADERS,
    _loader_gedi,
    _loader_gedi_l4a_monthly,
    _loader_gedi_l4d,
    _loader_ornl_agb_bgb,
    _loader_spawn,
    _loader_wcmc,
)
from app.registries.carbon_pool_models import builtin_carbon_models
from app.services import carbon_pool_service, carbon_service


REFERENCE_KEYS = (
    "GEDI",  # GEDI L4B
    "GEDI_L4A_MONTHLY",
    "GEDI_L4D",
    "ORNL_AGB_BGB",
    "ORNL_BGB",
    "SPAWN",  # Spawn & Gibbs
    "WCMC",  # canonical UNEP-WCMC GEE reference
    "CTREES_AGB_100M",
    "HANSEN_TREECOVER_AGB_PROXY",
    "CHLORIS_AGB_STOCK",
)


def test_requested_reference_datasets_have_compatible_models():
    for dataset_key in REFERENCE_KEYS:
        models = builtin_carbon_models(dataset_key)
        assert any(
            dataset_key in model["metadata_json"]["compatible_reference_datasets"] for model in models
        ), dataset_key


def test_reference_presets_are_explicitly_fitted_during_analysis():
    for dataset_key in REFERENCE_KEYS:
        models = builtin_carbon_models(dataset_key)
        reference_model = next(model for model in models if model["name"] == f"pool_rf_{dataset_key.lower()}")
        metadata = reference_model["metadata_json"]
        assert metadata["method"] == "reference_raster"
        assert metadata["training_mode"] == "reference_raster"
        assert "per AOI" in reference_model["description"]


def test_reference_presets_are_exposed_in_the_analysis_dataset_list(monkeypatch):
    models = builtin_carbon_models()
    monkeypatch.setattr(carbon_service, "list_carbon_models", lambda _db: models)
    monkeypatch.setattr(carbon_service.dataset_repo, "get_overrides_by_key", lambda _db, _key: {})
    monkeypatch.setattr(
        carbon_service,
        "_dataset_runtime_status",
        lambda _key, _meta: {
            "is_configured": True,
            "requires_configuration": False,
            "availability_error": None,
        },
    )

    datasets = carbon_service.get_carbon_dataset_list(object(), require_model=True)
    by_key = {dataset["key"]: dataset for dataset in datasets}
    for dataset_key in REFERENCE_KEYS:
        assert dataset_key in by_key
        assert by_key[dataset_key]["compatible_model_count"] >= 1


def test_external_reference_presets_enter_the_pool_analysis_path(monkeypatch):
    selected = ("CTREES_AGB_100M", "HANSEN_TREECOVER_AGB_PROXY", "CHLORIS_AGB_STOCK")
    monkeypatch.setattr(
        carbon_pool_service,
        "analyze_carbon_pool",
        lambda _db, data: {"selected_model": data["model_name"]},
    )
    for dataset_key in selected:
        model_name = f"pool_rf_{dataset_key.lower()}"
        result = carbon_service.analyze_carbon(
            object(),
            {
                "aoi": {"west": 100, "south": -5, "east": 101, "north": -4},
                "reference_dataset": dataset_key,
                "model_name": model_name,
            },
        )
        assert result["selected_model"] == model_name


def test_enabling_reference_models_preserves_specialized_dataset_loaders():
    assert _LOADERS["GEDI"] is _loader_gedi
    assert _LOADERS["GEDI_L4A_MONTHLY"] is _loader_gedi_l4a_monthly
    assert _LOADERS["GEDI_L4D"] is _loader_gedi_l4d
    assert _LOADERS["ORNL_AGB_BGB"] is _loader_ornl_agb_bgb
    assert _LOADERS["SPAWN"] is _loader_spawn
    assert _LOADERS["WCMC"] is _loader_wcmc
    assert "HANSEN_TREECOVER_AGB_PROXY" in _LOADERS
    assert "CHLORIS_AGB_STOCK" in _LOADERS
    assert "CTREES_AGB_100M" in _LOADERS
