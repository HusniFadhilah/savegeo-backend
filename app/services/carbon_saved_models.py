"""Frozen reference-regression models shared by training and map inference."""
import hashlib

import ee

from app.core.config import get_settings
from app.services.gee_common import AnalysisError
from app.inference.safe_ensemble import parse_ensemble


FEATURES = ["blue", "green", "red", "nir", "swir1", "swir2", "ndvi", "ndmi", "elevation", "slope"]
PREPROCESSING_VERSION = "landsat-c2-l2-annual-median-dem90-s1-db-v1"
PREDICTOR_CONTRACT = {
    "optical": "LT05+LE07 before 2013; LC08+LC09 from 2021; LC08 otherwise; C02/T1_L2",
    "reflectance": "SR*0.0000275-0.2",
    "mask": "QA_PIXEL bits 1,2,3,4,5 clear; QA_RADSAT=0",
    "composite": "calendar-year median; detritus only adjacent-year gap fill",
    "indices": "normalizedDifference nir/red and nir/swir1",
    "terrain": "COPERNICUS/DEM/GLO30 mosaic EPSG:4326 at 90m; EE Terrain.slope",
    "radar": "COPERNICUS/S1_GRD IW VV+VH calendar-year median dB",
    "inputs": "float32; masked predictors excluded",
}
LEGACY_L8_PREPROCESSING_VERSION = "landsat8-c2-l2-annual-median-dem90-s1-db-v1"
LEGACY_L8_PREDICTOR_CONTRACT = {**PREDICTOR_CONTRACT, "optical": "LC08 only from 2013; C02/T1_L2"}
SUPPORTED_PREDICTOR_CONTRACTS = {PREPROCESSING_VERSION: PREDICTOR_CONTRACT,
                                 LEGACY_L8_PREPROCESSING_VERSION: LEGACY_L8_PREDICTOR_CONTRACT}


def validate_serving_contract(metadata):
    contract = metadata.get("inference_contract") or {}
    if (not isinstance(contract.get("preprocessing_version"), str)
            or contract.get("preprocessing_version") not in SUPPORTED_PREDICTOR_CONTRACTS
            or contract.get("predictors") != SUPPORTED_PREDICTOR_CONTRACTS.get(contract.get("preprocessing_version"))
            or contract.get("provider") != "builtin_gee"
            or contract.get("output_transform") != "max(0,prediction)"
            or contract.get("dependencies")
            or not set(contract.get("feature_names", [])).issubset(set(FEATURES + ["s1_vv", "s1_vh"]))):
        raise ValueError("Ensemble preprocessing is not supported by this serving adapter")
    for field in ("feature_names", "training_bbox", "reference_year", "sample_scale_m", "target_pool", "target_unit"):
        if contract.get(field) != metadata.get(field):
            raise ValueError(f"Ensemble contract disagrees with metadata {field}")
    analysis_years = contract.get("analysis_years")
    reference_year = metadata.get("reference_year")
    if (not isinstance(analysis_years, list) or not analysis_years
            or any(type(year) is not int or not 1984 <= year <= 2200 for year in analysis_years)
            or len(set(analysis_years)) != len(analysis_years)):
        raise ValueError("Explicit unique permitted analysis years are required")
    transfer_years = sorted(set(analysis_years) - {reference_year})
    temporal_scope = contract.get("temporal_extrapolation")
    if transfer_years:
        if (not isinstance(temporal_scope, dict)
                or temporal_scope.get("mode") != "exploratory_extrapolation"
                or temporal_scope.get("reference_year") != reference_year
                or temporal_scope.get("extrapolation_years") != transfer_years
                or temporal_scope.get("validation_status") != "not_temporally_validated"
                or temporal_scope.get("year_composite_status") != "partial_until_calendar_year_complete"):
            raise ValueError("Cross-year estimates require an explicitly signed exploratory extrapolation scope")
    elif temporal_scope is not None:
        raise ValueError("Temporal extrapolation scope must match at least one permitted non-reference year")
    if contract.get("feature_grid") != {"crs": "EPSG:4326", "scale_m": metadata.get("sample_scale_m"), "resampling": "nearest"}:
        raise ValueError("Explicit feature grid matching training support is required")
    if ("s1_vv" in contract["feature_names"]) != ("s1_vh" in contract["feature_names"]):
        raise ValueError("Radar features must be supplied as VV/VH pair")
    if "s1_vv" in contract["feature_names"] and any(year < 2015 for year in contract["analysis_years"]):
        raise ValueError("Radar releases require years with Sentinel-1 coverage")
    if contract["preprocessing_version"] == LEGACY_L8_PREPROCESSING_VERSION and any(year < 2013 for year in contract["analysis_years"]):
        raise ValueError("Landsat 8 only contract requires years from 2013")
    return contract


def predictors(region, year, feature_names, fill_gaps=False, *, preprocessing_version=PREPROCESSING_VERSION):
    from app.services.carbon_pool_service import _landsat_predictors

    if preprocessing_version not in SUPPORTED_PREDICTOR_CONTRACTS:
        raise ValueError("Unsupported predictor preprocessing version")
    if preprocessing_version == LEGACY_L8_PREPROCESSING_VERSION:
        if year < 2013:
            raise ValueError("Landsat 8 only contract requires years from 2013")
        image = _landsat_predictors(region, year, fill_gaps=fill_gaps, include_landsat9=False)
    else:
        image = _landsat_predictors(region, year, fill_gaps=fill_gaps)
    if "s1_vv" in feature_names:
        radar = (ee.ImageCollection("COPERNICUS/S1_GRD").filterBounds(region)
                 .filterDate(f"{year}-01-01", f"{year + 1}-01-01")
                 .filter(ee.Filter.eq("instrumentMode", "IW"))
                 .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VV"))
                 .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VH")))
        image = image.addBands(radar.select(["VV", "VH"]).median().rename(["s1_vv", "s1_vh"]))
    return image.select(feature_names)


def tree_string(estimator, names):
    """Lossless numeric sklearn tree export to EE's R tree format."""
    tree = estimator.tree_
    lines = [f"1) root {tree.n_node_samples[0]} 0 0"]

    def visit(node, number, depth):
        feature = tree.feature[node]
        if feature < 0:
            return
        for child, sign, child_number in [(tree.children_left[node], "<=", number * 2),
                                           (tree.children_right[node], ">", number * 2 + 1)]:
            leaf = tree.children_left[child] == tree.children_right[child]
            value = float(tree.value[child].reshape(-1)[0])
            lines.append(f"{'  ' * depth}{child_number}) {names[feature]}{sign}{tree.threshold[node]:.17g} "
                         f"{tree.n_node_samples[child]} 0 {value:.17g}" + (" *" if leaf else ""))
            visit(child, child_number, depth + 1)

    if tree.n_node_samples.size == 1:
        lines[0] = f"1) root {tree.n_node_samples[0]} 0 {float(tree.value[0].reshape(-1)[0]):.17g} *"
    else:
        visit(0, 1, 1)
    return "\n".join(lines) + "\n"


def ensemble_image(image, artifact):
    # sklearn's tree predictor casts features to float32 before comparisons.
    image = image.toFloat()
    trees = artifact["trees"]
    if artifact["algorithm"] == "gradient_boosting":
        output = ee.Image.constant(artifact["initial_prediction"]).toDouble()
        for tree in trees:
            term = image.classify(ee.Classifier.decisionTree(tree).setOutputMode("REGRESSION"))
            output = output.add(term.multiply(artifact["learning_rate"]))
    else:
        output = image.classify(ee.Classifier.decisionTreeEnsemble(trees).setOutputMode("REGRESSION"))
    return output.max(0).rename("agb").updateMask(image.mask().reduce(ee.Reducer.min()))


def saved_model_image(roi, model, dataset_meta, analysis_year=None):
    # Re-resolve from the registry for synchronous/export callers as well as jobs.
    from app.db.session import SessionLocal
    with SessionLocal() as database:
        verified = saved_reference_models(name=model["name"], db=database, internal=True)
    if not verified or verified[0].get("artifact_sha256") != model.get("artifact_sha256"):
        raise AnalysisError("Rilis model tidak lagi disetujui atau tidak dapat diverifikasi.", 409,
                            extra={"code": "model_release_invalid"})
    model = verified[0]
    info = model["metadata_json"]
    contract = validate_serving_contract(info)
    if int(analysis_year or info["covariate_year"]) not in contract["analysis_years"]:
        raise AnalysisError("Tahun analisis di luar izin rilis model.", 422)
    if dataset_meta.get("target_pool") != contract["target_pool"] or dataset_meta.get("unit") != contract["target_unit"]:
        raise AnalysisError("Target atau unit referensi tidak cocok dengan model.", 422)
    bbox = info["training_bbox"]
    if not ee.Geometry.Rectangle(bbox, proj="EPSG:4326", geodesic=False).contains(roi.bounds(maxError=100), maxError=100).getInfo():
        raise AnalysisError("AOI berada di luar cakupan kalibrasi model. Pilih model dengan cakupan wilayah yang sesuai.", 422)
    requested = dataset_meta.get("selection_year") or dataset_meta.get("year")
    if isinstance(requested, int) and requested != info["reference_year"]:
        raise AnalysisError(f"Model dikalibrasi terhadap referensi {info['reference_year']}. Pilih tahun tersebut atau gunakan raster referensi langsung.", 422)
    root = get_settings().model_path.resolve()
    path = (root / info["frozen_ensemble_file"]).resolve()
    if (root / info["frozen_ensemble_file"]).is_symlink() or path.parent != root or not path.is_file():
        raise AnalysisError(
            "Artefak model tersimpan belum tersedia pada backend ini.", 503,
            extra={"code": "saved_model_artifact_unavailable"},
        )
    if hashlib.sha256(path.read_bytes()).hexdigest() != info["artifact_sha256"]:
        raise AnalysisError(
            "Checksum artefak model tidak sesuai. Deploy ulang paket model yang lengkap.", 503,
            extra={"code": "saved_model_artifact_checksum_mismatch"},
        )
    # Parse the same bounded grammar used by evaluation, on the verified bytes.
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != model["artifact_sha256"]:
        raise AnalysisError("Artefak berubah selama pemuatan.", 409)
    artifact, _ = parse_ensemble(raw, info["feature_names"])
    covariate_year = int(analysis_year or info["covariate_year"])
    detritus_model = info.get("target_pool") in {"litter_carbon", "deadwood_carbon"} or info.get(
        "target_dataset_key"
    ) in {"TROPICAL_LITTER_REFERENCE", "TROPICAL_DEADWOOD_REFERENCE"}
    image = predictors(roi, covariate_year, info["feature_names"], fill_gaps=detritus_model,
                       preprocessing_version=contract["preprocessing_version"])
    # Feature support is fixed by the signed release, independently of the
    # display tile resolution. Upsampling a map must not rebuild features at 30m.
    image = image.reproject(crs=contract["feature_grid"]["crs"], scale=contract["feature_grid"]["scale_m"])
    prediction = ensemble_image(image, artifact)
    if detritus_model:
        labels = (
            ee.ImageCollection("GOOGLE/DYNAMICWORLD/V1")
            .filterBounds(roi)
            .filterDate(f"{covariate_year}-01-01", f"{covariate_year + 1}-01-01")
        )
        if not labels.size().getInfo():
            raise AnalysisError(f"Dynamic World tahun {covariate_year} belum tersedia untuk memetakan tutupan pohon.", 404)
        tree_cover = labels.select("label").mode().eq(1)
        mangrove = ee.ImageCollection("LANDSAT/MANGROVE_FORESTS").mosaic().select("1").unmask(0).eq(1)
        tropical = ee.Image.pixelLonLat().select("latitude").abs().lte(23.5)
        prediction = prediction.updateMask(tree_cover.And(mangrove.Not()).And(tropical))
    return prediction, {
        "n_samples": info["n_samples"], "validation_samples": info["validation_samples"],
        "validation_metrics": info["validation_metrics"], "validation_type": info.get("validation_type", "spatial_reference_holdout"),
        "source_url": info.get("source_url"), "source_data_kind": info.get("source_data_kind", "reference_raster"),
        "validation_note": (
            f"Estimasi temporal eksploratif untuk {covariate_year}; model dilatih pada referensi {info['reference_year']}. "
            f"Metrik validasi hanya mengukur holdout spasial tahun {info['reference_year']} dan tidak mengukur akurasi transfer {covariate_year}. "
            "Transfer tahun dan akurasi lapangan belum divalidasi. Komposit tahun berjalan parsial sampai tahun kalender lengkap."
            if covariate_year != info["reference_year"] else
            "Validasi terhadap raster referensi pada blok spasial terpisah; akurasi lapangan belum ditetapkan."
        ),
        "covariate_year": covariate_year, "reference_covariate_year": info["covariate_year"], "training_bbox": bbox,
        "temporal_extrapolation": covariate_year != info["reference_year"],
        "temporal_validation_status": "not_temporally_validated" if covariate_year != info["reference_year"] else "reference_year_spatial_holdout_only",
        "year_composite_status": "partial_until_calendar_year_complete" if covariate_year != info["reference_year"] else "reference_year_composite",
        "deployment_mode": "frozen_ensemble", "trained_at": info["trained_at"],
        "map_resolution_m": 30,
        "reference_support_m": info.get("sample_scale_m"),
        "predictor_gap_fill": "adjacent_year_composite" if detritus_model else None,
        "display_mask": "dynamic_world_tree_cover_excluding_mangroves" if detritus_model else None,
    }


def saved_reference_models(target_dataset=None, name=None, db=None, *, internal=False):
    from contextlib import nullcontext
    from app.db.models.uploaded_model import UploadedModel
    from app.db.session import SessionLocal

    with (nullcontext(db) if db is not None else SessionLocal()) as db:
        query = db.query(UploadedModel).filter_by(model_type="carbon", is_active=True, lifecycle_state="active")
        if name:
            query = query.filter_by(name=name)
        models = []
        for row in query.all():
            meta = row.metadata_json or {}
            if meta.get("method") != "saved_reference_ensemble":
                continue
            if target_dataset and target_dataset not in meta.get("compatible_reference_datasets", []):
                continue
            from app.services import model_lifecycle
            try:
                validate_serving_contract(meta)
                evaluation = model_lifecycle.latest_evaluation(db, row)
                if not model_lifecycle.has_current_approval(db, row, evaluation):
                    continue
                path = model_lifecycle.artifact_path(row)
                if not path.is_relative_to(get_settings().model_path.resolve()):
                    continue
            except (ValueError, OSError):
                continue
            except Exception as exc:
                from fastapi import HTTPException
                if isinstance(exc, HTTPException):
                    continue
                raise
            item = row.to_dict_public()
            # The application-internal loader needs execution metadata; public
            # catalog responses retain only the explicit scientific allowlist.
            if internal:
                item.update(metadata_json=dict(meta), artifact_sha256=row.artifact_sha256,
                            approval_digest=row.approval_digest,
                            release_manifest_sha256=row.release_manifest_sha256)
            models.append(item)
        return models
