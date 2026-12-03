"""
carbon_dataset_registry.py — Central registry for carbon reference datasets.

Single source of truth for GEE asset IDs, band names, transforms, units,
and target pool metadata. All backend touch points (app.py, training/) read
from here instead of maintaining their own dataset dicts.

See: backend/docs/carbon-datasets.md
     backend/docs/model-registry-strategy.md
"""
import logging

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# Registry metadata (no GEE dependency)
# ─────────────────────────────────────────────

# fmt: off
CARBON_DATASET_REGISTRY: dict[str, dict] = {
    "WCMC": {
        "key":         "WCMC",
        "name":        "WCMC Carbon Density",
        "full_name":   "UN WCMC Global Above & Belowground Biomass Carbon Density v1.0",
        "gee_id":      "WCMC/biomass_carbon_density/v1_0",
        "gee_type":    "ImageCollection",
        "band":        "carbon_tonnes_per_ha",   # fallback: "carbon"
        "output_band": "agb",
        "unit":        "Mg C/ha",
        "target_pool": "aboveground_belowground_biomass_carbon",
        "resolution":  300,
        "year":        2010,
        "year_range":  [2010, 2010],
        "transform":   "none",
        "pool_analysis": True,
        "description": "Global above- and belowground biomass carbon density circa 2010. Training target for WCMC-compatible models.",
        "notes":       "Official Earth Engine band: carbon_tonnes_per_ha. Already in C units — no 0.47 needed.",
    },
    "ESA_CCI": {
        "key":         "ESA_CCI",
        "name":        "ESA CCI Biomass",
        "full_name":   "ESA CCI Above-Ground Biomass v6.0",
        "gee_id":      "ESA/CCI/Above_Ground_Biomass/V6_0",
        "gee_type":    "ImageCollection",
        "band":        "agb",
        "output_band": "agb",
        "unit":        "Mg C/ha",
        "target_pool": "aboveground_biomass_carbon",
        "resolution":  100,
        "year":        2022,
        "year_range":  [2007, 2022],
        "available_years": [2007, 2010, 2015, 2016, 2017, 2018, 2019, 2020, 2021, 2022],
        "transform":   "multiply_0.47",
        "description": "ESA CCI Above-Ground Biomass v6.0. Band 'agb' is Mg dry biomass/ha at 100 m; multiplied by 0.47 to estimate Mg C/ha.",
        "notes":       "Earth Engine v6.0 annual maps: 2007, 2010, 2015-2022. Nearest available year is used when no exact annual map exists.",
        "deprecated": True,
        "replacement_key": "ESA_CCI_BIOMASS_V7_COG",
    },
    "GEDI": {
        "key":         "GEDI",
        "name":        "GEDI L4B Biomass",
        "full_name":   "NASA GEDI Level 4B Gridded Biomass Density",
        "gee_id":      "LARSE/GEDI/GEDI04_B_002",
        "gee_type":    "Image",
        "band":        "MU",
        "output_band": "agb",
        "unit":        "Mg C/ha",
        "target_pool": "aboveground_biomass_carbon",
        "resolution":  1000,
        "year":        2020,
        "year_range": [2019, 2021],
        "transform":   "multiply_0.47",
        "pool_analysis": True,
        "description": "NASA GEDI L4B v2 gridded AGBD at 1 km, based on observations from April 2019 to August 2021. MU x 0.47 for carbon.",
        "notes":       "MU is biomass density Mg/ha. Multiply by 0.47 for carbon. Unmasked to 0 for training sampling.",
    },
    "GEDI_L4A_MONTHLY": {
        "key":         "GEDI_L4A_MONTHLY",
        "name":        "GEDI L4A Monthly",
        "full_name":   "NASA GEDI Level 4A Monthly AGBD Composite",
        "gee_id":      "LARSE/GEDI/GEDI04_A_002_MONTHLY",
        "gee_type":    "ImageCollection",
        "band":        "agbd",
        "output_band": "agb",
        "unit":        "Mg C/ha",
        "target_pool": "aboveground_biomass_carbon",
        "resolution":  25,
        "year":        2020,
        "year_range": [2019, 2025],
        "transform":   "multiply_0.47",
        "pool_analysis": True,
        "description": "GEDI L4A monthly footprint AGBD at 25 m, not continuous wall-to-wall coverage. Quality-filtered agbd x 0.47 for carbon.",
        "notes": "Annual median of valid footprints (l4_quality_flag=1, degrade_flag=0); no fallback to a different observation year.",
    },
    "GEDI_L4B_STACK": {
        "key":         "GEDI_L4B_STACK",
        "name":        "GEDI L4B + Predictor Stack",
        "full_name":   "NASA GEDI L4B with S2/S1/DEM/DW Predictor Stack",
        "gee_id":      "LARSE/GEDI/GEDI04_B_002",
        "gee_type":    "Image",
        "band":        "MU",
        "output_band": "agb",
        "unit":        "Mg C/ha",
        "target_pool": "aboveground_biomass_carbon",
        "resolution":  1000,
        "year":        2020,
        "year_range": [2019, 2021],
        "transform":   "multiply_0.47",
        "description": "GEDI L4B with full predictor stack (S2, S1, DEM, Dynamic World). GEE model comparison workflow.",
        "notes":       "Same GEE source as GEDI key. Separate key for workflows that use the full predictor stack.",
        "deprecated": True,
        "replacement_key": "GEDI",
    },
    "GEDI_L4D": {
        "key":         "GEDI_L4D",
        "name":        "GEDI L4D Imputed AGBD",
        "full_name":   "NASA GEDI Level 4D Imputed Waveforms AGBD",
        "gee_id":      "LARSE/GEDI/GEDI04_D_002",
        "gee_type":    "ImageCollection",
        "band":        "agbd",
        "output_band": "agb",
        "unit":        "Mg C/ha",
        "target_pool": "aboveground_biomass_carbon",
        "resolution":  30,
        "data_value_kind": "imputed",
        "year":        2023,
        "year_range": [2023, 2023],
        "transform":   "multiply_0.47",
        "description": "GEDI L4D 30 m imputed AGBD from k-NN fusion of GEDI footprint products and Landsat time series. agbd × 0.47 for carbon density.",
        "notes":       "Uses QA == 1 valid pixels where available. Product is centered on target year 2023; date range reflects source GEDI observations in the GEE catalog.",
        "source_year_range": [2019, 2023],
        "pool_analysis": True,
    },
    "SPAWN": {
        "key":         "SPAWN",
        "name":        "Spawn & Gibbs AGB Carbon",
        "full_name":   "NASA/ORNL Global Aboveground Biomass Carbon Density (Spawn & Gibbs 2020)",
        "gee_id":      "NASA/ORNL/biomass_carbon_density/v1",
        "gee_type":    "ImageCollection",
        "band":        "agb",
        "output_band": "agb",
        "unit":        "Mg C/ha",
        "target_pool": "aboveground_biomass_carbon",
        "resolution":  300,
        "year":        2010,
        "year_range":  [2010, 2010],
        "transform":   "none",
        "description": "Spawn & Gibbs (2020) global AGB carbon density. Already in Mg C/ha — no 0.47 needed.",
        "notes":       "Carbon units (not biomass). Uses same GEE collection as ORNL_AGB_BGB but only agb band.",
    },
    "ORNL_AGB_BGB": {
        "key":         "ORNL_AGB_BGB",
        "name":        "ORNL AGB+BGB Carbon",
        "full_name":   "NASA/ORNL Combined Aboveground + Belowground Biomass Carbon (Spawn 2020)",
        "gee_id":      "NASA/ORNL/biomass_carbon_density/v1",
        "gee_type":    "ImageCollection",
        "band":        "agb+bgb",
        "output_band": "agb",
        "unit":        "Mg C/ha",
        "target_pool": "combined_biomass_carbon",
        "resolution":  300,
        "year":        2010,
        "year_range":  [2010, 2010],
        "transform":   "add_agb_bgb",
        "pool_analysis": True,
        "description": "Combined aboveground + belowground carbon. Sum of agb and bgb bands, both already Mg C/ha.",
        "notes":       "Output band named 'agb' for pipeline compatibility but represents combined pool. Do not compare directly with aboveground-only datasets.",
    },
    "OPENLANDMAP_SOC": {
        "key":         "OPENLANDMAP_SOC",
        "name":        "OpenLandMap SOC",
        "full_name":   "OpenLandMap Soil Organic Carbon Density (USDA-6A1C) v02",
        "gee_id":      "OpenLandMap/SOL/SOL_ORGANIC-CARBON_USDA-6A1C_M/v02",
        "gee_type":    "Image",
        "band":        "b0",
        "output_band": "agb",
        "unit": "5 g/kg (native encoded values)",
        "target_pool": "soil_organic_carbon",
        "resolution":  250,
        "year":        2019,
        "year_range":  [2019, 2019],
        "transform":   "none",
        "description": "Legacy unscaled OpenLandMap surface SOC target. One encoded value represents 5 g/kg; retained for existing trained model targets.",
        "notes": "Not Mg C/ha. Use OPENLANDMAP_SOC_G_KG for physical g/kg values. Legacy models require verified target scaling or retraining before migration.",
        "deprecated": True,
        "replacement_key": "OPENLANDMAP_SOC_G_KG",
    },
    "OPENLANDMAP_SOC_G_KG": {
        "key":         "OPENLANDMAP_SOC_G_KG",
        "name":        "OpenLandMap SOC (0 cm, g/kg)",
        "full_name":   "OpenLandMap v02 Soil Organic Carbon Content at 0 cm - physical g/kg",
        "gee_id":      "OpenLandMap/SOL/SOL_ORGANIC-CARBON_USDA-6A1C_M/v02",
        "gee_type":    "Image",
        "band":        "b0",
        "output_band": "agb",
        "unit":        "g/kg",
        "target_pool": "soil_organic_carbon",
        "resolution":  250,
        "year":        2018,
        "year_range":  [2018, 2018],
        "transform":   "multiply_5",
        "native_value_scale": 5,
        "description": "OpenLandMap v02 surface SOC concentration at 0 cm. Encoded b0 values x 5 give g/kg; 2018 is the release year, not an annual carbon-stock snapshot.",
        "notes":       "Concentration, not Mg C/ha or a soil stock. Stock totals require depth, bulk density and coarse-fragment information. Legacy unscaled models are not automatically compatible.",
    },
    "ESA_CCI_SATIO_AGB": {
        "key":         "ESA_CCI_SATIO_AGB",
        "name":        "ESA CCI AGB (sat-io)",
        "full_name":   "ESA CCI Aboveground Biomass via sat-io Community Asset",
        "gee_id":      "projects/sat-io/open-datasets/ESA/ESA_CCI_AGB",
        "gee_type":    "ImageCollection",
        "band":        "AGB",
        "output_band": "agb",
        "unit":        "Mg C/ha",
        "target_pool": "aboveground_biomass_carbon",
        "resolution":  100,
        "year":        2020,
        "year_range":  [2010, 2020],
        "available_years": [2010, 2017, 2018, 2019, 2020],
        "transform":   "multiply_0.47",
        "description": "ESA CCI AGB via sat-io community GEE asset. AGB band in Mg biomass/ha × 0.47.",
        "notes":       "Community asset — verify band name with bandNames() before production use. May not be accessible in all GEE projects.",
        "deprecated":  True,
        "replacement_key": "ESA_CCI_BIOMASS_V7_COG",
    },
    # Legacy proxy — kept for backward compatibility. Use GEDI or ESA_CCI instead.
    "Simard": {
        "key":         "Simard",
        "name":        "Simard Forest Height (proxy)",
        "full_name":   "Simard Global Forest Height → Biomass proxy (Hansen treecover × 2.0)",
        "gee_id":      "UMD/hansen/global_forest_change_2023_v1_11",
        "gee_type":    "Image",
        "band":        "treecover2000",
        "output_band": "agb",
        "unit":        "Mg/ha (proxy)",
        "target_pool": "aboveground_biomass_carbon",
        "resolution":  1000,
        "year":        2011,
        "year_range":  [2011, 2011],
        "transform":   "multiply_2.0",
        "description": "Legacy Hansen tree cover × 2.0 proxy. Not a real biomass dataset. Retained for backward compatibility.",
        "notes":       "DEPRECATED. Use GEDI, ESA_CCI, or SPAWN for actual biomass reference.",
        "deprecated":  True,
        "replacement_key": "CTREES_AGB_100M",
    },
}
# fmt: on

# ─────────────────────────────────────────────
# ArcGIS Living Atlas carbon datasets
# provider_type = "arcgis_living_atlas" → stats via computeHistograms,
# tiles via /api/arcgis/tiles/<key>/{z}/{y}/{x}
# ─────────────────────────────────────────────
# fmt: off
SOIL_DEPTH_INTERVALS = [(0, 5), (5, 15), (15, 30), (30, 60), (60, 100), (100, 200)]
OPENLANDMAP_SOC_PERIODS = {2005: (2000, 2005), 2010: (2005, 2010), 2015: (2010, 2015), 2020: (2015, 2020), 2022: (2020, 2022)}


def _soil_reference(key: str, depth: tuple[int, int], *, concentration: bool = False) -> dict:
    top, bottom = depth
    direct = depth == (0, 30) and not concentration
    return {
        "key": key,
        "name": f"SoilGrids SOC {'concentration' if concentration else 'stock'} {top}-{bottom} cm",
        "full_name": f"ISRIC SoilGrids v2 SOC {'concentration' if concentration else 'stock'} {top}-{bottom} cm",
        "gee_id": "projects/soilgrids-isric/" + ("soc_mean" if concentration else "ocs_mean" if direct else "soc_mean"),
        "gee_type": "Image", "band": f"soc_{top}-{bottom}cm_mean" if concentration else "ocs_0-30cm_mean" if direct else "derived_stock",
        "output_band": "agb", "unit": "g/kg" if concentration else "Mg C/ha",
        "target_pool": "soil_organic_carbon", "quantity": "concentration" if concentration else "stock_density",
        "depth_cm": [top, bottom], "resolution": 250, "year": 2020, "year_range": [2020, 2020],
        "source_period": "SoilGrids v2 baseline (not annual observations)", "product_version": "2.0",
        "pool_analysis": True, "transform": "divide_10" if concentration else "none" if direct else "soil_stock_integration",
        "vis_min": 0, "vis_max": 100 if concentration else 150 if bottom == 30 else 400,
        "vis_palette": ["fff7ec", "fdbb84", "e34a33", "7f0000"],
        "description": (f"SoilGrids v2, {top}-{bottom} cm. " + ("Concentration in g/kg; no carbon total is computed." if concentration else "Official directly modeled 0-30 cm stock in Mg C/ha." if direct else "Derived stock from SOC, bulk density, coarse fragments and layer thickness; distinct from the official OCS map.") + " Static baseline; 2020 identifies product generation, not the observation year of every soil profile."),
        "attribution": "ISRIC SoilGrids v2, CC BY 4.0",
        "source_url": "https://docs.isric.org/globaldata/soilgrids/SoilGrids_faqs_01.html",
        "training_capable": True,
    }


CARBON_DATASET_REGISTRY["ORNL_BGB"] = {
    "key": "ORNL_BGB", "name": "NASA/ORNL BGB Carbon", "full_name": "NASA/ORNL Belowground Living Biomass Carbon Density",
    "gee_id": "NASA/ORNL/biomass_carbon_density/v1", "gee_type": "ImageCollection", "band": "bgb", "output_band": "agb",
    "unit": "Mg C/ha", "target_pool": "belowground_biomass_carbon", "quantity": "stock_density",
    "resolution": 300, "year": 2010, "year_range": [2010, 2010], "source_period": "2010",
    "transform": "none", "pool_analysis": True, "uncertainty_band": "bgb_uncertainty", "uncertainty_type": "standard_error",
    "vis_min": 0, "vis_max": 60, "vis_palette": ["ffffcc", "c2e699", "78c679", "238443", "005a32"],
    "description": "Living root biomass carbon, already Mg C/ha; no additional carbon fraction. Global 2010 baseline with propagated standard error. Soil organic carbon is a separate pool.",
    "source_url": "https://developers.google.com/earth-engine/datasets/catalog/NASA_ORNL_biomass_carbon_density_v1",
    "attribution": "NASA/ORNL, Spawn & Gibbs (2020)", "training_capable": True,
}
CARBON_DATASET_REGISTRY["SOILGRIDS_OCS_0_30CM"] = _soil_reference("SOILGRIDS_OCS_0_30CM", (0, 30))
for _top, _bottom in SOIL_DEPTH_INTERVALS:
    _key = f"SOILGRIDS_SOC_{_top}_{_bottom}CM_G_KG"
    CARBON_DATASET_REGISTRY[_key] = _soil_reference(_key, (_top, _bottom), concentration=True)
for _bottom in (100, 200):
    _key = f"SOILGRIDS_SOC_STOCK_0_{_bottom}CM"
    CARBON_DATASET_REGISTRY[_key] = _soil_reference(_key, (0, _bottom))
for _bottom in (30, 100):
    _key = f"OPENLANDMAP_SOC_STOCK_0_{_bottom}CM_30M"
    CARBON_DATASET_REGISTRY[_key] = {
        "key": _key, "name": f"OpenLandMap-soildb SOC stock 0-{_bottom} cm",
        "full_name": f"OpenLandMap-soildb v1 modeled SOC stock 0-{_bottom} cm",
        "gee_id": "projects/global-pasture-watch/assets/gsm-30m/v1/oc_iso_10694_1995_mg_cm3",
        "gee_type": "ImageCollection", "band": "mg_cm3", "output_band": "agb", "unit": "Mg C/ha",
        "target_pool": "soil_organic_carbon", "quantity": "stock_density", "depth_cm": [0, _bottom],
        "resolution": 30, "year": 2022, "year_range": [2000, 2022], "available_years": list(OPENLANDMAP_SOC_PERIODS),
        "periods": OPENLANDMAP_SOC_PERIODS, "product_version": "v1 (20250204)", "pool_analysis": True,
        "native_value_scale": 0.1, "transform": "density_depth_integration",
        "vis_min": 0, "vis_max": 150 if _bottom == 30 else 400, "vis_palette": ["fff7ec", "fdbb84", "e34a33", "7f0000"],
        "description": f"SOC stock 0-{_bottom} cm in Mg C/ha, integrated from modeled density at 30 m. Select the source period; latest available period: 2020-2022. Local field accuracy requires independent soil measurements.",
        "notes": "UINT16 density x0.1 gives kg C/m3; depth integration gives Mg C/ha. See author tutorial for encoding.",
        "provider_type": "gee_community",
        "source_url": "https://github.com/openlandmap/soildb/blob/main/OpenLandMap_soildb_tutorial.ipynb",
        "attribution": "OpenGeoHub / OpenLandMap-soildb, CC BY", "training_capable": True,
    }


CARBON_ARCGIS_REGISTRY: dict[str, dict] = {
    "WCMC_Carbon_ArcGIS": {
        "key":              "WCMC_Carbon_ArcGIS",
        "provider_type":    "arcgis_living_atlas",
        "name":             "WCMC Biomass Carbon Density (ArcGIS)",
        "full_name":        "WCMC Global Above & Belowground Biomass Carbon Density — ArcGIS Living Atlas",
        "arcgis_service_url": "https://geoxc-prod-im.bd.esri.com/arcgis/rest/services/biomass_carbon_density/ImageServer",
        "arcgis_item_id":   None,
        "band":             "Band_1",
        "unit":             "Mg C/ha",
        "target_pool":      "aboveground_belowground_biomass_carbon",
        "resolution":       300,
        "year":             2010,
        "year_range":       [2010, 2010],
        "time_aware":       False,
        "vis_min":          0,
        "vis_max":          300,
        "vis_palette":      ["f7fcf5","e5f5e0","c7e9c0","a1d99b","74c476","41ab5d","238b45","006d2c","00441b"],
        "transform":        "none",
        "description":      "Global AGB+BGB biomass carbon density, 300m resolution, circa 2010. Source: UN WCMC, hosted on ArcGIS Living Atlas.",
        "attribution":      "UN WCMC / ArcGIS Living Atlas",
        "limitations":      ["Static 2010 snapshot; does not reflect recent forest loss or gain.", "AGB+BGB combined — not directly comparable to AGB-only models."],
        "deprecated": True,
        "replacement_key": "WCMC",
    },
    "UNEP_WCMC_Biomass": {
        "key":              "UNEP_WCMC_Biomass",
        "provider_type":    "arcgis_living_atlas",
        "name":             "UNEP-WCMC World Biomass Carbon",
        "full_name":        "UNEP-WCMC Above & Belowground Biomass Carbon (tonnes C/ha)",
        "arcgis_service_url": "https://data-gis.unep-wcmc.org/portal/sharing/servers/8a8d4e24683a46e6b039aea78c8af20f/rest/services/World_Biomass_Carbon/ImageServer",
        "arcgis_item_id":   None,
        "band":             "Band_1",
        "unit":             "Mg C/ha",
        "target_pool":      "aboveground_belowground_biomass_carbon",
        "resolution":       300,
        "year":             2010,
        "year_range":       [2010, 2010],
        "time_aware":       False,
        "vis_min":          0,
        "vis_max":          300,
        "vis_palette":      ["fff7fb","ece2f0","d0d1e6","a6bddb","67a9cf","3690c0","02818a","016c59","014636"],
        "transform":        "none",
        "description":      "Global AGB+BGB biomass carbon density from UNEP-WCMC World Conservation Monitoring Centre. 300m, circa 2010.",
        "attribution":      "UNEP-WCMC / ArcGIS Living Atlas",
        "histogram_geom_type": "esriGeometryEnvelope",  # this service requires bbox, not polygon
        "limitations":      ["Static 2010 snapshot.", "Use bbox envelope for statistics (polygon geometry unsupported by this service)."],
        "deprecated": True,
        "replacement_key": "WCMC",
    },
    "UNEP_WCMC_Biomass_SOC": {
        "key":              "UNEP_WCMC_Biomass_SOC",
        "provider_type":    "arcgis_living_atlas",
        "name":             "UNEP-WCMC Biomass + Soil Carbon",
        "full_name":        "UNEP-WCMC Above/Belowground Biomass + Soil Organic Carbon to 1m (tonnes C/ha)",
        "arcgis_service_url": "https://data-gis.unep-wcmc.org/portal/sharing/servers/374a99fc76574f72bb8c71af7b428d0a/rest/services/World_Biomass_and_Soil_Carbon/ImageServer",
        "arcgis_item_id":   None,
        "band":             "Band_1",
        "unit":             "Mg C/ha",
        "target_pool":      "total_ecosystem_carbon",
        "resolution":       300,
        "year":             2010,
        "year_range":       [2010, 2010],
        "time_aware":       False,
        "vis_min":          0,
        "vis_max":          600,
        "vis_palette":      ["ffffe5","f7fcb9","d9f0a3","addd8e","78c679","41ab5d","238443","006837","004529"],
        "transform":        "none",
        "description":      "Combined AGB+BGB biomass carbon + soil organic carbon to 1m depth. High values in peatland regions (incl. Sumatra/Kalimantan). 300m, circa 2010.",
        "attribution":      "UNEP-WCMC / ArcGIS Living Atlas",
        "histogram_geom_type": "esriGeometryEnvelope",
        "limitations":      ["Includes SOC to 1m — much higher than AGB-only datasets; not compatible with AGB models.", "Use bbox envelope for statistics."],
    },
}
# fmt: on

# ─────────────────────────────────────────────
# External / Open-Data raster carbon datasets
# provider_type = "external_raster" → stats via HTTP REST/WCS/COG;
# COG entries use AOI-windowed reads and expose no GEE tile URL.
# ─────────────────────────────────────────────
# fmt: off
CARBON_EXTERNAL_REGISTRY: dict[str, dict] = {
    "SOILGRIDS_SOC_30CM": {
        "key":              "SOILGRIDS_SOC_30CM",
        "provider_type":    "external_raster",
        "name":             "SoilGrids SOC 0–30cm",
        "full_name":        "ISRIC SoilGrids v2.0 — Soil Organic Carbon 0–30 cm depth-weighted mean",
        "service_url":      "https://rest.isric.org/soilgrids/v2.0/properties/query",
        "source_url":       "https://www.isric.org/explore/soilgrids",
        "band":             "soc",
        "unit":             "g/kg",
        "target_pool":      "soil_organic_carbon",
        "resolution":       250,
        "year":             2017,
        "year_range":       [2017, 2017],
        "time_aware":       False,
        "transform":        "divide_10",  # native dg/kg → g/kg
        "description":      "ISRIC SoilGrids v2.0 SOC at 0–30 cm depth-weighted mean, 250 m global. Point queries via REST API; stock uses SOC, bulk density (bdod), and coarse-fragment volume (cfvo) correction. SOC pool — do not compare totals with aboveground biomass datasets.",
        "attribution":      "ISRIC — World Soil Information (SoilGrids v2.0 / Poggio et al. 2021)",
        "limitations":      [
            "SOC pool — not comparable with aboveground biomass carbon.",
            "No tile rendering: sampled point statistics are available; stock is a 0–30 cm derived estimate.",
            "API rate-limited; large AOI statistics use ≤100 sample points.",
        ],
        "vis_min":          0,
        "vis_max":          80,
        "vis_palette":      ["fff5eb","fee6ce","fdd0a2","fdae6b","fd8d3c","f16913","d94801","8c2d04"],
        "ingestion_method": "soilgrids_rest",
        "training_capable": True,
        "depths":           ["0-5cm", "5-15cm", "15-30cm"],
        "deprecated": True,
        "replacement_key": "SOILGRIDS_OCS_0_30CM",
    },
    "GLOBAL_MANGROVE_WATCH_AGB": {
        "key":              "GLOBAL_MANGROVE_WATCH_AGB",
        "provider_type":    "external_raster",
        "name":             "GMW Mangrove Extent (mask only)",
        "full_name":        "JAXA Global Mangrove Watch — extent/change mask (1996-2020, 25 m)",
        "service_url":      None,
        "source_url":       "https://www.eorc.jaxa.jp/ALOS/en/dataset/gmw_e.htm",
        "band":             "extent",
        "unit":             "binary mask",
        "target_pool":      "mangrove_extent_mask",
        "resolution":       25,
        "year":             2020,
        "year_range":       [1996, 2020],
        "time_aware":       False,
        "transform":        "none",
        "description":      "JAXA Global Mangrove Watch is an extent/change mask, not an above-ground biomass raster. Keep it for mangrove masking only; use CTREES_AGB_100M or a verified mangrove AGB product for carbon density.",
        "attribution":      "JAXA / Global Mangrove Watch Consortium",
        "limitations":      [
            "Mangrove ecosystems only — results invalid for terrestrial forest areas.",
            "This registry entry is not a biomass/carbon reference and cannot produce Mg C/ha statistics.",
            "No direct AGB download is configured; do not select it for carbon estimation.",
        ],
        "vis_min":          0,
        "vis_max":          1,
        "vis_palette":      ["f7fcfd","e0ecf4","bfd3e6","9ebcda","8c96c6","88419d","6e016b"],
        "training_capable": False,
        "deprecated":       True,
        "replacement_key":  "CTREES_AGB_100M",
        "ingestion_method": "mask_only",
    },
    # ── Experimental / 2026 ─────────────────────────────────────────────────
    "ESA_BIOMASS_2026": {
        "key":              "ESA_BIOMASS_2026",
        "provider_type":    "esa_biomass_external",
        "name":             "ESA Biomass 2026 (Experimental)",
        "full_name":        "ESA Biomass Mission — Forest Woody Biomass Carbon (2026, experimental)",
        "service_url":      "https://earth.esa.int/eogateway/missions/biomass",
        "source_url":       "https://earth.esa.int/eogateway/missions/biomass",
        # raster_url: admin-configured via env var ESA_BIOMASS_2026_URL or set here as a public COG URI.
        # Leave None until a product URL is confirmed.
        "raster_url":       None,
        "band":             "agb",
        "output_band":      "agb",
        "unit":             "Mg C/ha",
        "target_pool":      "forest_woody_biomass_carbon",
        "resolution":       25,
        "year":             2026,
        "year_range":       [2026, 2026],
        "time_aware":       False,
        # biomass → carbon: multiply by 0.47 only if the product delivers Mg biomass/ha
        "transform":        "multiply_0.47",
        "ingestion_method": "cloud_geotiff_ee",   # loaded via ee.Image.loadGeoTIFF(url)
        "experimental":     True,
        "training_capable": False,  # enable once raster_url is verified and stable
        "description":      (
            "ESA BIOMASS mission data, open data since 2026-01-26. "
            "Experimental provider: availability depends on configured ESA product raster. "
            "URL configured via env var ESA_BIOMASS_2026_URL or registry raster_url field. "
            "Forest-focused, global mission; coverage and accuracy depend on ESA product available."
        ),
        "attribution":      "European Space Agency (ESA) BIOMASS mission",
        "limitations":      [
            "Experimental: raster URL must be configured before use (env var ESA_BIOMASS_2026_URL or registry raster_url).",
            "If URL not set, backend returns clear error — not a silent crash.",
            "Forest woody biomass carbon pool only; not valid for non-forest areas.",
            "Unit interpretation (biomass vs. carbon) must match ESA product documentation. multiply_0.47 applied if product is Mg biomass/ha.",
            "Not available for training until raster_url is verified and training_capable is set to True.",
            "Coverage and accuracy depend on ESA BIOMASS mission product maturity at time of access.",
        ],
        "vis_min":          0,
        "vis_max":          300,
        "vis_palette":      ["f7fcf5","e5f5e0","c7e9c0","a1d99b","74c476","41ab5d","238b45","006d2c","00441b"],
        "launch_date":      "2024-04",
        "data_open_date":   "2026-01-26",
    },
    "CHLORIS_AGB_STOCK": {
        "key":              "CHLORIS_AGB_STOCK",
        "provider_type":    "chloris_platform",
        "name":             "Chloris AGB Carbon Stock",
        "full_name":        "Chloris Platform Annual Above-Ground Biomass Stock",
        "service_url":      "https://app.chloris.earth/api/reportingUnit/",
        "source_url":       "https://app.chloris.earth/",
        # Optional override: set CHLORIS_AGB_STOCK_URL or CHLORIS_STOCK_URL to
        # a direct HTTPS/gs:// GeoTIFF. Otherwise the adapter first resolves a
        # licensed Chloris downloads.json and then falls back to the public
        # Planetary Computer chloris-biomass STAC collection.
        "raster_url":       None,
        "band":             "stock",
        "output_band":      "agb",
        "unit":             "Mg C/ha",
        "target_pool":      "aboveground_biomass_carbon",
        "resolution":       4633,
        "year":             2019,
        "year_range":       [2003, 2019],
        "time_aware":       True,
        "transform":        "multiply_0.47",
        # The open STAC stock asset stores tonnes of biomass per pixel. It is
        # converted to Mg C/ha after loading; licensed Chloris rasters retain
        # the x0.47 biomass-to-carbon transform above.
        "planetary_computer_transform": "tonnes_per_pixel_to_mg_c_ha",
        "ingestion_method": "chloris_downloads_index",
        "chloris_product":  "stock",
        "requires_auth":    False,
        "experimental":     False,
        "training_capable": False,
        "pool_analysis":   True,
        "description":      (
            "Chloris annual above-ground biomass stock. The backend prefers a "
            "licensed Chloris reporting-unit GeoTIFF (including 2024/2025 when licensed) "
            "when configured and otherwise "
            "loads the public Planetary Computer chloris-biomass STAC asset "
            "(2003-2019, ~4.6 km). Open stock values are converted from tonnes per "
            "pixel to Mg C/ha using a 0.47 carbon fraction."
        ),
        "attribution":      "Chloris Geospatial / Microsoft Planetary Computer",
        "limitations":      [
            "Chloris 2024/2025 requires licensed annual GeoTIFFs or a reporting unit with raster download rights; only configured/indexed years are selectable.",
            "The public Planetary Computer fallback covers 2003-2019 at circa 4.6 km. Licensed rasters use CHLORIS_STOCK_RESOLUTION_M (default 30 m).",
            "The public collection is licensed CC BY-NC-SA-4.0 and is for non-commercial/share-alike use; review the license before production use.",
            "Licensed stock GeoTIFFs must be readable by the backend and preferably support HTTP range reads; reporting-unit spatial coverage is limited to its licensed sites.",
            "Uses above-ground biomass stock only; belowground and soil carbon are not included.",
            "Open stock values are per pixel, then normalized to Mg C/ha using pixel area and a 0.47 carbon fraction.",
        ],
        "vis_min":          0,
        "vis_max":          250,
        "vis_palette":      ["f7fcf5","e5f5e0","c7e9c0","a1d99b","74c476","41ab5d","238b45","006d2c","00441b"],
    },
    "HANSEN_TREECOVER_AGB_PROXY": {
        "key":              "HANSEN_TREECOVER_AGB_PROXY",
        "provider_type":    "external_raster",
        "name":             "Hansen Treecover AGB Proxy",
        "full_name":        "Hansen GFC 2023 — Treecover AGB Carbon Proxy (30 m)",
        "service_url":      None,  # tiled — no single URL
        "tile_url_template": "https://storage.googleapis.com/earthenginepartners-hansen/GFC-2023-v1.11/Hansen_GFC-2023-v1.11_treecover2000_{lat_tile}_{lon_tile}.tif",
        "lossyear_url_template": "https://storage.googleapis.com/earthenginepartners-hansen/GFC-2023-v1.11/Hansen_GFC-2023-v1.11_lossyear_{lat_tile}_{lon_tile}.tif",
        "mask_lossyear":    True,
        "is_tiled":         True,
        "tile_size_deg":    10,
        "source_url":       "https://earthenginepartners.appspot.com/science-2013-global-forest",
        "band":             "treecover2000",
        "unit":             "Mg C/ha",
        "target_pool":      "aboveground_biomass_carbon",
        "resolution":       30,
        "year":             2023,
        "year_range":       [2000, 2023],
        "available_years":  list(range(2000, 2024)),
        "time_aware":       False,
        "transform":        "multiply_0.94",  # % cover × 2.0 Mg biomass/ha × 0.47 C fraction ≈ × 0.94
        "data_value_kind":  "derived",
        "description":      "Hansen GFC v1.11 treecover2000 band as AGB carbon proxy. Forest cover (%) × 0.94 ≈ Mg C/ha. S2 spectral features correlate strongly with tree cover — expected R² 0.4–0.6. PROXY: not a calibrated biomass map.",
        "notes":            "Retained as a first-class reference for existing Hansen-compatible models. Use CTREES_AGB_100M for new calibrated biomass workflows; do not mix model targets across datasets.",
        "attribution":      "Hansen/UMD/Google/USGS/NASA — Global Forest Change v1.11 (2023)",
        "limitations":      [
            "AGB PROXY only — treecover × 2.0 Mg/ha × 0.47 C fraction; not a validated biomass measurement.",
            "treecover2000 baseline — does not account for post-2000 deforestation without lossyear masking.",
            "Tile peta dirender melalui proxy COG backend; statistik tetap dihitung dari pembacaan AOI.",
            "nodata=255 (non-land pixels); 0 = non-forest land, valid label.",
        ],
        "vis_min":          0,
        "vis_max":          100,
        "vis_palette":      ["fff5f0","fee0d2","fcbba1","fc9272","fb6a4a","ef3b2c","cb181d","a50f15","67000d"],
        "nodata":           255,
        "ingestion_method": "cog_rasterio",
        "training_capable": True,
        "pool_analysis":   True,
        # GEE native dataset for tile visualization (stats/labels still from cog_rasterio)
        "gee_vis_id":   "UMD/hansen/global_forest_change_2023_v1_11",
        "gee_vis_band": "treecover2000",
    },
    "ESA_CCI_BIOMASS_COG": {
        "key":              "ESA_CCI_BIOMASS_COG",
        "provider_type":    "external_raster",
        "name":             "ESA CCI Biomass (COG, non-GEE)",
        "full_name":        "ESA CCI Aboveground Biomass V4.0 — public COG (CEDA archive, no GEE)",
        "service_url":      None,  # tiled — no single URL
        "tile_url_template": "https://dap.ceda.ac.uk/neodc/esacci/biomass/data/agb/maps/v4.0/geotiff/{year}/{tile_id}_ESACCI-BIOMASS-L4-AGB-MERGED-100m-{year}-fv4.0.tif?download=1",
        "is_tiled":         True,
        "tile_size_deg":    10,
        "source_url":       "https://catalogue.ceda.ac.uk/uuid/af60720c1e404a9e9d2c145d2b2ead4e",
        "band":             "agb",
        "unit":             "Mg C/ha",
        "target_pool":      "aboveground_biomass_carbon",
        "resolution":       100,
        "year":             2020,
        "year_range":       [2010, 2020],
        "available_years":  [2010, 2017, 2018, 2019, 2020],
        "time_aware":       False,
        "transform":        "multiply_0.47",  # ESA CCI band is Mg biomass/ha -> Mg C/ha
        "description":      (
            "ESA CCI Biomass v4.0 AGB map (Mg biomass/ha, x0.47 for carbon), 100 m, "
            "10x10 degree GeoTIFF tiles served anonymously (no login) from CEDA's dap.ceda.ac.uk "
            "archive. Verified 2026-07-09: HTTP 200, byte-range (accept-ranges) capable, no auth "
            "required. Byte ranges are fetched through SaveGeo's bounded HTTPS proxy. "
            "Real calibrated AGB (not a proxy), unlike HANSEN_TREECOVER_AGB_PROXY."
        ),
        "attribution":      "ESA Climate Change Initiative (CCI) Biomass project / CEDA",
        "limitations": [
            ("Tile naming is SW-corner-based (e.g. N00E000, S10E110) — ocean/no-data tiles simply "
             "don't exist server-side (404), handled as a missing tile, not an error."),
            "Available years: 2010, 2017, 2018, 2019, 2020 only (no continuous annual coverage).",
            "Tile peta dirender melalui proxy COG backend; statistik dihitung dari pembacaan AOI windowed.",
        ],
        "vis_min":          0,
        "vis_max":          300,
        "vis_palette":      ["f7fcf5","e5f5e0","c7e9c0","a1d99b","74c476","41ab5d","238b45","006d2c","00441b"],
        "nodata":           0,
        "ingestion_method": "cog_rasterio",
        "training_capable": True,
        "deprecated":       True,
        "replacement_key":  "ESA_CCI_BIOMASS_V7_COG",
    },
    "ESA_CCI_BIOMASS_V7_COG": {
        "key":              "ESA_CCI_BIOMASS_V7_COG",
        "provider_type":    "external_raster",
        "name":             "ESA CCI Biomass v7 (COG)",
        "full_name":        "ESA CCI Aboveground Biomass v7.0 — public COG (CEDA)",
        "tile_origin":      "northwest",
        "service_url":      None,
        "tile_url_template": "https://dap.ceda.ac.uk/neodc/esacci/biomass/data/agb/maps/v7.0/geotiff/{year}/{tile_id}_ESACCI-BIOMASS-L4-AGB-MERGED-100m-{year}-fv7.0.tif?download=1",
        "is_tiled":         True,
        "tile_size_deg":    10,
        "source_url":       "https://catalogue.ceda.ac.uk/uuid/6429d1aafe1e43b9b414e4a5a7f8b903/",
        "band":             "agb",
        "unit":             "Mg C/ha",
        "target_pool":      "aboveground_biomass_carbon",
        "resolution":       100,
        "year":             2024,
        "year_range":       [2005, 2024],
        "available_years":  [2005, 2006, 2007, 2008, 2009, 2010, 2011, 2012, 2015, 2016, 2017, 2018, 2019, 2020, 2021, 2022, 2023, 2024],
        "time_aware":       True,
        "transform":        "multiply_0.47",
        "description":      (
            "ESA CCI Biomass v7.0 annual forest above-ground biomass maps. "
            "Global 100 m GeoTIFF tiles are read directly from the public CEDA archive "
            "and converted from Mg biomass/ha to Mg C/ha."
        ),
        "attribution":      "ESA Climate Change Initiative Biomass / CEDA",
        "limitations":      [
            "Maps are available for 2005-2012 and 2015-2024; 2013-2014 are not available.",
            "Forest woody above-ground biomass only; do not interpret as belowground or soil carbon.",
            "CEDA archive access is public but remains subject to the ESA CCI Biomass terms and citation requirements.",
            "Tile peta dirender melalui proxy COG backend; AOI statistics use windowed COG reads.",
        ],
        "vis_min":          0,
        "vis_max":          300,
        "vis_palette":      ["f7fcf5","e5f5e0","c7e9c0","a1d99b","74c476","41ab5d","238b45","006d2c","00441b"],
        "nodata":           0,
        "ingestion_method": "cog_rasterio",
        "training_capable": True,
    },
    "CTREES_AGB_100M": {
        "key":              "CTREES_AGB_100M",
        "provider_type":    "external_raster",
        "name":             "CTrees Global AGB",
        "full_name":        "CTrees Global Aboveground Biomass Density (100 m)",
        "gee_id":           "projects/sat-io/open-datasets/CTREES-GLOBAL-AGB-100M",
        "gee_type":         "ImageCollection",
        "gee_band":         "agb",
        "gee_scale_factor": 0.1,
        # CTrees allows a forest-specific carbon fraction. SAVEGEO uses 0.47
        # consistently with its other Indonesian AGB references.
        "carbon_fraction":  0.47,
        "service_url":      None,
        "global_url_template": "https://ctrees-agb-100m-global.s3.us-west-2.amazonaws.com/cogs/global_agb_100m_landsat0024_all_{year}_densenet_l1_agb_mosaic_100m_base_cd_ts.tif",
        "uncertainty_url_template": "https://ctrees-agb-100m-global.s3.us-west-2.amazonaws.com/cogs/global_agb_100m_landsat0024_all_{year}_densenet_l1_agb_mosaic_100m_base_cd_ts_uncertainty_sem.tif",
        "source_url":       "https://registry.opendata.aws/ctrees-agb-100m-global/",
        "band":             "agb",
        "unit":             "Mg C/ha",
        "target_pool":      "aboveground_biomass_carbon",
        "resolution":       100,
        "year":             2025,
        "year_range":       [2000, 2025],
        "available_years":  list(range(2000, 2026)),
        "time_aware":       True,
        # Raw CTrees COG values are int16 Mg biomass/ha scaled by 10.
        "transform":        "divide_10_multiply_0.47",
        "description":      (
            "CTrees global above-ground biomass density, annual 2000-2025 at 100 m. "
            "Public COGs are read through bounded HTTP range requests for the requested AOI, "
            "then converted from scaled biomass to Mg C/ha."
        ),
        "attribution":      "CTrees / Yang, Saatchi et al.",
        "limitations":      [
            "Each global COG is tens of gigabytes; only AOI windows should be read.",
            "AGB above-ground stock only; uncertainty is available as a separate COG asset.",
            "Raw values use a scale factor of 10 and nodata=-9999 before conversion.",
        ],
        "vis_min":          0,
        "vis_max":          300,
        "vis_palette":      ["f7fcf5","e5f5e0","c7e9c0","a1d99b","74c476","41ab5d","238b45","006d2c","00441b"],
        "nodata":           -9999,
        "ingestion_method": "cog_rasterio",
        "training_capable": True,
        "pool_analysis":   True,
    },
}
# fmt: on

# Choices for new training. Legacy metadata and loaders remain resolvable.
for _pool in ("litter", "deadwood"):
    _key = f"TROPICAL_{_pool.upper()}_REFERENCE"
    CARBON_DATASET_REGISTRY[_key] = {
        "key": _key, "name": f"{_pool.title()} carbon · tropical forest proxy",
        "full_name": f"NASA/ORNL AGB 2010 × UNFCCC climate/elevation {_pool} factors",
        "gee_id": "NASA/ORNL/biomass_carbon_density/v1", "gee_type": "ImageCollection",
        "band": "agb", "output_band": "agb", "unit": "Mg C/ha", "target_pool": f"{_pool}_carbon",
        "resolution": 300, "year": 2010, "year_range": [2010, 2010],
        "data_value_kind": "derived",
        "pool_analysis": True, "transform": "tropical_detritus_proxy", "training_capable": True,
        "source_url": "https://cdm.unfccc.int/methodologies/ARmethodologies/tools/ar-am-tool-12-v3.0.pdf",
        "description": "Derived tropical forest reference for regression training, not measured litter/deadwood. Climate/elevation-specific UNFCCC factors applied to 2010 living biomass; mangroves excluded. Annual estimates transfer fitted relationships to annual Landsat covariates and require field validation.",
        "notes": "Proxy training labels; no claim of independent field accuracy. Non-mangrove tropical forest domain only.",
    }

TRAINING_DATASET_KEYS: list[str] = [
    "WCMC", "GEDI", "GEDI_L4A_MONTHLY", "GEDI_L4D", "SPAWN",
    "ORNL_AGB_BGB", "OPENLANDMAP_SOC_G_KG", "UNEP_WCMC_Biomass_SOC",
    "HANSEN_TREECOVER_AGB_PROXY",
    "ESA_CCI_BIOMASS_V7_COG", "CTREES_AGB_100M",
]
TRAINING_DATASET_KEYS += [key for key, meta in CARBON_DATASET_REGISTRY.items() if meta.get("pool_analysis")]

# Datasets whose GEE loaders genuinely select an annual image/composite from
# the requested dataset_year. Static or multi-year products keep their registry
# baseline/coverage label even when the frontend sends dataset_year.
TEMPORAL_DATASET_KEYS = {
    "ESA_CCI",
    "GEDI_L4A_MONTHLY",
    "ESA_CCI_SATIO_AGB",
}


# ─────────────────────────────────────────────
# Metadata helpers (no GEE)
# ─────────────────────────────────────────────

def load_external_carbon_reference_ee(
    key: str,
    dataset_year: int | None = None,
    roi=None,
    return_metadata: bool = False,
):
    """Load an external cloud GeoTIFF carbon reference via ee.Image.loadGeoTIFF().

    Supports datasets in CARBON_EXTERNAL_REGISTRY with ingestion_method='cloud_geotiff_ee'
    or 'chloris_downloads_index'.
    URL resolved from (in priority order):
        1. Env var  {KEY}_URL  (e.g. ESA_BIOMASS_2026_URL)
        2. Registry field  raster_url

    Returns ee.Image with band 'agb'. Transform (multiply_0.47 etc.) applied.

    Raises ValueError if key unknown, ingestion_method mismatch, or URL not configured.
    """
    import os

    import ee

    meta = CARBON_EXTERNAL_REGISTRY.get(key)
    if meta is None:
        raise ValueError(f"Unknown external carbon dataset: '{key}'. Not in CARBON_EXTERNAL_REGISTRY.")

    ingestion_method = meta.get("ingestion_method")
    if ingestion_method not in {"cloud_geotiff_ee", "chloris_downloads_index"}:
        raise ValueError(
            f"Dataset '{key}' does not use cloud_geotiff_ee loading "
            f"(ingestion_method={ingestion_method!r}). "
            "Use ExternalRasterProvider for REST/rasterio-based datasets."
        )

    resolved_metadata: dict = {}
    if ingestion_method == "chloris_downloads_index":
        from app.services.chloris_service import resolve_chloris_download

        configured_url = (
            os.getenv(f"{key}_URL")
            or os.getenv(f"{key.upper()}_URL")
            or os.getenv("CHLORIS_STOCK_URL")
        )
        if configured_url:
            resolved = resolve_chloris_download(
                product=meta.get("chloris_product", "stock"),
                year=dataset_year,
            )
            raster_url = resolved.url
            resolved_metadata = resolved.metadata
        elif meta.get("raster_url"):
            raster_url = meta["raster_url"]
            resolved_metadata = {"source": "registry_raster_url"}
        else:
            try:
                resolved = resolve_chloris_download(
                    product=meta.get("chloris_product", "stock"),
                    year=dataset_year,
                )
                raster_url = resolved.url
                resolved_metadata = resolved.metadata
            except Exception as exc:  # noqa: BLE001 - surface a user-actionable setup error
                raise ValueError(
                    f"Could not resolve Chloris download for '{key}'. "
                    "Set CHLORIS_AGB_STOCK_URL/CHLORIS_STOCK_URL directly, or configure "
                    "CHLORIS_DATA_PATH, or configure CHLORIS_ORGANIZATION_ID plus "
                    "CHLORIS_REFRESH_TOKEN/CHLORIS_ID_TOKEN. The public Planetary Computer "
                    "fallback requires pystac-client and planetary-computer. Original error: "
                    f"{exc}"
                ) from exc
    else:
        raster_url = (
            os.getenv(f"{key}_URL")
            or os.getenv(f"{key.upper()}_URL")
            or meta.get("raster_url")
        )

    if ingestion_method == "chloris_downloads_index" and not raster_url:
        raise ValueError(f"No raster URL could be resolved for '{key}'.")

    if not raster_url:
        raise ValueError(
            f"No raster URL configured for '{key}'. "
            f"Set environment variable '{key.upper()}_URL' to a public Cloud GeoTIFF URI "
            "(gs://... or HTTPS COG), or set 'raster_url' in CARBON_EXTERNAL_REGISTRY."
        )

    logger.info(
        "Loading external carbon reference via GEE: %s (source=%s)",
        key,
        resolved_metadata.get("source", "configured_raster_url"),
    )
    try:
        img = ee.Image.loadGeoTIFF(raster_url).select(0).rename("agb")
    except Exception as load_err:
        raise ValueError(
            f"ee.Image.loadGeoTIFF failed for '{key}' (URL: {raster_url}). "
            f"Verify the URI is a public Cloud-Optimized GeoTIFF. Original error: {load_err}"
        ) from load_err

    if resolved_metadata.get("source") == "planetary_computer_stac":
        # The STAC collection declares 2147483647 as the uint32 nodata value
        # for the annual stock asset. Mask it before converting units so a
        # missing pixel cannot become an extreme carbon-density outlier.
        img = img.updateMask(img.neq(2147483647))

    if roi is not None:
        img = img.clip(roi)

    transform = meta.get("transform", "none")
    if resolved_metadata.get("source") == "planetary_computer_stac":
        transform = meta.get("planetary_computer_transform", transform)
    if transform == "multiply_0.47":
        img = img.multiply(0.47).rename("agb")
    elif transform == "tonnes_per_pixel_to_mg_c_ha":
        # Planetary Computer's open Chloris stock asset is documented as
        # tonnes of biomass per pixel. Convert to Mg C/ha for the common
        # carbon-analysis contract used by this service.
        pixel_area_ha = ee.Image.pixelArea().divide(10000)
        img = img.multiply(0.47).divide(pixel_area_ha).rename("agb")
    elif transform == "multiply_2.0":
        img = img.multiply(2.0).rename("agb")
    elif transform.startswith("multiply_"):
        try:
            factor = float(transform.split("_", 1)[1])
            img = img.multiply(factor).rename("agb")
        except ValueError:
            pass

    return (img, resolved_metadata) if return_metadata else img


def is_arcgis_carbon_dataset(key: str) -> bool:
    """Return True if key is an ArcGIS Living Atlas carbon dataset."""
    return key in CARBON_ARCGIS_REGISTRY


def get_arcgis_carbon_meta(key: str) -> dict | None:
    """Return ArcGIS carbon dataset metadata, or None if not found."""
    return CARBON_ARCGIS_REGISTRY.get(key)


def is_external_carbon_dataset(key: str) -> bool:
    """Return True if key is an external raster / open-data carbon dataset."""
    return key in CARBON_EXTERNAL_REGISTRY


def get_external_carbon_meta(key: str) -> dict | None:
    """Return external raster carbon dataset metadata, or None if not found."""
    return CARBON_EXTERNAL_REGISTRY.get(key)


def get_dataset_meta(key: str, dataset_year: int | None = None) -> dict:
    """
    Return metadata dict for a dataset key.

    For time-series datasets the returned 'year' field reflects dataset_year
    when provided. Static and multi-year products keep their registry baseline
    or coverage label so the UI does not imply a year that was not selected in
    GEE.
    Falls back to a minimal 'unknown' dict for unrecognised keys so callers
    don't have to guard against None.
    """
    # Check external raster registry
    if key in CARBON_EXTERNAL_REGISTRY:
        meta = dict(CARBON_EXTERNAL_REGISTRY[key])
        if key == "CHLORIS_AGB_STOCK":
            from app.services.chloris_service import chloris_dataset_metadata

            meta = chloris_dataset_metadata(meta, dataset_year)
        meta["is_temporal"] = meta.get("time_aware", False)
        meta["requested_year"] = dataset_year
        meta["gee_id"] = None
        return meta

    # Check ArcGIS registry
    if key in CARBON_ARCGIS_REGISTRY:
        meta = dict(CARBON_ARCGIS_REGISTRY[key])
        meta["is_temporal"] = False
        meta["requested_year"] = dataset_year
        meta["gee_id"] = None
        return meta

    entry = CARBON_DATASET_REGISTRY.get(key)
    if entry is None:
        logger.warning(f"Unknown dataset key: '{key}'")
        return {
            "key":         key,
            "name":        "Unknown",
            "full_name":   "Unknown",
            "gee_id":      None,
            "band":        None,
            "unit":        "Mg/ha",
            "target_pool": "unknown",
            "resolution":  "N/A",
            "year":        dataset_year,
            "year_range":  None,
            "transform":   "none",
            "description": "N/A",
            "notes":       "",
        }

    meta = dict(entry)
    if meta.get("periods"):
        selected = dataset_year if dataset_year is not None else entry["year"]
        if selected not in meta["periods"]:
            raise ValueError(f"Unavailable source period for {key}: {selected}")
        start, end = meta["periods"][selected]
        meta.update(year=f"{start}-{end}", source_period=f"{start}-{end}", selection_year=selected,
                    is_temporal=True, requested_year=dataset_year)
        return meta
    meta["is_temporal"] = key in TEMPORAL_DATASET_KEYS
    meta["requested_year"] = dataset_year

    if dataset_year is not None and key in TEMPORAL_DATASET_KEYS:
        meta["year"] = dataset_year
    elif key not in TEMPORAL_DATASET_KEYS:
        year_range = meta.get("year_range")
        if isinstance(year_range, list) and len(year_range) == 2 and year_range[0] != year_range[1]:
            meta["year"] = f"{year_range[0]}-{year_range[1]}"

    return meta


def list_dataset_keys(include_legacy: bool = False) -> list[str]:
    """Return current GEE references; legacy keys require an explicit request."""
    keys = list(CARBON_DATASET_REGISTRY.keys())
    if not include_legacy:
        keys = [k for k in keys if not CARBON_DATASET_REGISTRY[k].get("deprecated")]
    return keys

def canonical_carbon_dataset_key(key: str) -> str:
    """Resolve exact target aliases only; dataset versions/scales are not aliases."""
    # Both loaders use the identical GEDI image, MU band and carbon fraction.
    # Predictor stacks belong to model metadata, not to the reference raster.
    return "GEDI" if key == "GEDI_L4B_STACK" else key


# ─────────────────────────────────────────────
# GEE loader
# ─────────────────────────────────────────────

def load_carbon_reference_ee(
    key: str,
    dataset_year: int = 2020,
    roi=None,
    unmask_for_training: bool = False,
):
    """
    Load a carbon reference dataset from GEE and return an ee.Image
    with a single band named 'agb'.

    Args:
        key: Dataset key from CARBON_DATASET_REGISTRY.
        dataset_year: Year to select for time-series datasets.
        roi: Optional ee.Geometry — used for filtering ImageCollections.
        unmask_for_training: If True, unmask no-data pixels to 0 (needed for
            GEE sampling so sparse datasets don't block training point collection).

    Returns:
        ee.Image with band 'agb' in units defined by the dataset's unit field.

    Raises:
        ValueError: Unknown key or loading failure.
    """
    import ee  # local import — requires ee.Initialize() already called

    entry = CARBON_DATASET_REGISTRY.get(key)
    if entry is None and key in CARBON_EXTERNAL_REGISTRY and key in _LOADERS:
        # CTrees is also served as a public COG in the external-raster catalog,
        # but its annual ImageCollection is more efficient for bounded GEE
        # zonal statistics. Keep the external catalog entry authoritative.
        entry = CARBON_EXTERNAL_REGISTRY[key]
    if entry is None:
        available = list_dataset_keys(include_legacy=True)
        raise ValueError(
            f"Unknown dataset key: '{key}'. Available: {available}"
        )

    logger.info(f"Loading carbon reference dataset: {key} (year={dataset_year})")

    try:
        img = _LOADERS[key](entry, dataset_year, roi, unmask_for_training, ee)
    except KeyError:
        raise ValueError(f"No GEE loader implemented for dataset key: '{key}'")

    if unmask_for_training and not entry.get("pool_analysis"):
        img = img.unmask(0)

    return img


# ─────────────────────────────────────────────
# Per-dataset GEE loader implementations
# ─────────────────────────────────────────────

def _loader_wcmc(entry, dataset_year, roi, unmask, ee):
    # The catalog publishes an annual image under /2010 with the documented
    # `carbon_tonnes_per_ha` band. Avoid bandNames().getInfo() here: it makes a
    # blocking Earth Engine metadata request on every AOI analysis and was the
    # source of repeated client-side timeouts for this static 300 m reference.
    image_id = f"{entry['gee_id']}/{entry.get('year', 2010)}"
    return ee.Image(image_id).select("carbon_tonnes_per_ha").rename("agb")


def _loader_esa_cci(entry, dataset_year, roi, unmask, ee):
    collection = ee.ImageCollection(entry["gee_id"])
    if roi:
        collection = collection.filterBounds(roi)
    # The end date is exclusive; include the whole requested calendar year.
    year_collection = collection.filterDate(
        f"{dataset_year}-01-01", f"{dataset_year + 1}-01-01"
    )
    size = year_collection.size().getInfo()
    if size == 0:
        raise ValueError(f"ESA_CCI: no image for requested year {dataset_year}")
    img = year_collection.first()
    return img.select("agb").multiply(0.47).rename("agb")


def _loader_ctrees_gee(entry, dataset_year, roi, unmask, ee):
    """Load one annual CTrees AGB layer and convert dry biomass to carbon."""
    year = int(dataset_year)
    collection = ee.ImageCollection(entry["gee_id"]).filterDate(
        f"{year}-01-01", f"{year + 1}-01-01"
    )
    if roi:
        collection = collection.filterBounds(roi)
    if collection.size().getInfo() == 0:
        raise ValueError(f"CTREES_AGB_100M: no image for requested year {year}")
    image = ee.Image(collection.first())
    raw = image.select(entry.get("gee_band", "agb"))
    scale_factor = ee.Number(image.get("agb_scale_factor"))
    carbon_fraction = float(entry.get("carbon_fraction", 0.47))
    return raw.multiply(scale_factor).multiply(carbon_fraction).rename("agb")


def _loader_gedi(entry, dataset_year, roi, unmask, ee):
    img = ee.Image(entry["gee_id"])
    return img.select("MU").multiply(0.47).rename("agb")


def _loader_gedi_l4a_monthly(entry, dataset_year, roi, unmask, ee):
    collection = ee.ImageCollection(entry["gee_id"]).filterDate(
        f"{dataset_year}-01-01", f"{dataset_year + 1}-01-01"
    )
    if roi:
        collection = collection.filterBounds(roi)
    size = collection.size().getInfo()
    if size == 0:
        raise ValueError(f"GEDI_L4A_MONTHLY: no observations for requested year {dataset_year} and AOI")

    def mask_quality(img):
        return img.updateMask(img.select("l4_quality_flag").eq(1)).updateMask(img.select("degrade_flag").eq(0))

    img = collection.map(mask_quality).select("agbd").median()
    return img.multiply(0.47).rename("agb")


def _loader_gedi_l4b_stack(entry, dataset_year, roi, unmask, ee):
    # Same GEE source as GEDI; key distinction is the workflow context
    img = ee.Image(entry["gee_id"])
    return img.select("MU").multiply(0.47).rename("agb")


def _loader_gedi_l4d(entry, dataset_year, roi, unmask, ee):
    collection = ee.ImageCollection(entry["gee_id"])
    if roi:
        collection = collection.filterBounds(roi)

    def mask_valid(img):
        band_names = img.bandNames()
        agbd = img.select("agbd")
        qa_mask = ee.Image(
            ee.Algorithms.If(
                band_names.contains("QA"),
                img.select("QA").eq(1),
                ee.Image(1),
            )
        )
        return agbd.updateMask(qa_mask)

    img = collection.map(mask_valid).median()
    return img.multiply(0.47).rename("agb")


def _loader_spawn(entry, dataset_year, roi, unmask, ee):
    img = ee.ImageCollection(entry["gee_id"]).first()
    return img.select("agb").rename("agb")


def _loader_ornl_agb_bgb(entry, dataset_year, roi, unmask, ee):
    img = ee.ImageCollection(entry["gee_id"]).first()
    agb = img.select("agb")
    bgb = img.select("bgb")
    return agb.add(bgb).rename("agb")


def _loader_openlandmap_soc(entry, dataset_year, roi, unmask, ee):
    # Keep legacy model labels unchanged; the corrected reference applies the
    # documented scale of 5 for physical g/kg (never Mg C/ha).
    img = ee.Image(entry["gee_id"])
    return img.select("b0").multiply(entry.get("native_value_scale", 1)).rename("agb")


def soilgrids_stock_image(depth_cm, ee):
    """Integrate fine-earth SOC stock; keep missing property pixels masked."""
    soc = ee.Image("projects/soilgrids-isric/soc_mean")
    bd = ee.Image("projects/soilgrids-isric/bdod_mean")
    cf = ee.Image("projects/soilgrids-isric/cfvo_mean")
    layers = []
    for top, bottom in SOIL_DEPTH_INTERVALS:
        thickness = min(bottom, depth_cm[1]) - max(top, depth_cm[0])
        if thickness <= 0:
            continue
        suffix = f"_{top}-{bottom}cm_mean"
        concentration = soc.select("soc" + suffix).divide(10)  # g/kg
        density = bd.select("bdod" + suffix).divide(100)  # g/cm3
        fine_earth = cf.select("cfvo" + suffix).divide(1000).clamp(0, 1).multiply(-1).add(1)
        layers.append(concentration.multiply(density).multiply(thickness / 10).multiply(fine_earth).rename("agb"))
    result = layers[0]
    for layer in layers[1:]:
        result = result.add(layer)
    return result.rename("agb")


def _loader_pool_reference(entry, dataset_year, roi, unmask, ee):
    if entry.get("transform") == "tropical_detritus_proxy":
        from app.services.detritus_reference import reference_image

        return reference_image("litter" if "LITTER" in entry["key"] else "deadwood", ee)
    if entry["key"] == "ORNL_BGB":
        return ee.Image(ee.ImageCollection(entry["gee_id"]).first()).select("bgb").rename("agb")
    if entry.get("periods"):
        start, end = entry["periods"][dataset_year]
        total = None
        for top, bottom in [(0, 30), (30, 60), (60, 100)]:
            if bottom > entry["depth_cm"][1]:
                break
            image = ee.Image(entry["gee_id"] + f"/{start}_{end}_b{top}_{bottom}cm")
            raw = image.select("mg_cm3")
            # Author's tutorial: physical density is UINT16 / 10. 65535 is nodata.
            stock = raw.updateMask(raw.neq(65535)).multiply(entry["native_value_scale"]).multiply((bottom - top) / 100 * 10)
            total = stock if total is None else total.add(stock)
        return total.rename("agb")
    if entry["transform"] == "soil_stock_integration":
        return soilgrids_stock_image(entry["depth_cm"], ee)
    image = ee.Image(entry["gee_id"]).select(entry["band"])
    if entry["transform"] == "divide_10":
        image = image.divide(10)
    return image.rename("agb")


def _loader_esa_cci_satio_agb(entry, dataset_year, roi, unmask, ee):
    collection = ee.ImageCollection(entry["gee_id"])
    if roi:
        collection = collection.filterBounds(roi)
    year_col = collection.filterDate(
        f"{dataset_year}-01-01", f"{dataset_year + 1}-01-01"
    )
    size = year_col.size().getInfo()
    if size == 0:
        raise ValueError(f"ESA_CCI_SATIO_AGB: no image for requested year {dataset_year}")
    img = year_col.first()
    # Verify band name at runtime — community asset band names can vary
    band_names = img.bandNames().getInfo()
    logger.info(f"ESA_CCI_SATIO_AGB available bands: {band_names}")
    candidate = next((b for b in ("AGB", "agb", "AGB_mean") if b in band_names), None)
    if candidate is None:
        logger.warning(f"ESA_CCI_SATIO_AGB: unexpected bands {band_names}, selecting band 0")
        return img.select(0).multiply(0.47).rename("agb")
    return img.select(candidate).multiply(0.47).rename("agb")


def _loader_simard(entry, dataset_year, roi, unmask, ee):
    hansen = ee.Image(entry["gee_id"])
    return hansen.select("treecover2000").multiply(2.0).rename("agb")


def _loader_hansen_proxy(entry, dataset_year, roi, unmask, ee):
    """Load the explicitly derived Hansen tree-cover carbon proxy."""
    image = ee.Image(entry.get("gee_vis_id") or entry["tile_url_template"])
    treecover = image.select("treecover2000").multiply(0.94)
    if entry.get("mask_lossyear"):
        # Hansen lossyear values 1..23 represent loss in 2001..2023.
        # Keep baseline tree cover that had not yet been lost by the chosen year.
        latest_loss_code = max(0, min(23, int(dataset_year) - 2000))
        loss_year = image.select("lossyear")
        treecover = treecover.updateMask(loss_year.eq(0).Or(loss_year.gt(latest_loss_code)))
    return treecover.rename("agb")


def _loader_chloris(entry, dataset_year, roi, unmask, ee):
    """Load configured/licensed or public Chloris COG through the shared resolver."""
    return load_external_carbon_reference_ee(entry["key"], dataset_year, roi=roi)


_LOADERS = {
    "WCMC":               _loader_wcmc,
    "ESA_CCI":            _loader_esa_cci,
    "CTREES_AGB_100M":    _loader_ctrees_gee,
    "GEDI":               _loader_gedi,
    "GEDI_L4A_MONTHLY":   _loader_gedi_l4a_monthly,
    "GEDI_L4B_STACK":     _loader_gedi_l4b_stack,
    "GEDI_L4D":           _loader_gedi_l4d,
    "SPAWN":              _loader_spawn,
    "ORNL_AGB_BGB":       _loader_ornl_agb_bgb,
    "OPENLANDMAP_SOC":    _loader_openlandmap_soc,
    "OPENLANDMAP_SOC_G_KG": _loader_openlandmap_soc,
    "ESA_CCI_SATIO_AGB":  _loader_esa_cci_satio_agb,
    "Simard":             _loader_simard,
}
for _key, _meta in CARBON_DATASET_REGISTRY.items():
    if _meta.get("pool_analysis"):
        # Preserve specialized loaders for GEDI, ORNL, WCMC, and other sources.
        _LOADERS.setdefault(_key, _loader_pool_reference)

# External references can also be used as raster targets for a per-analysis RF.
# Their public COG tile path remains the source layer shown in the UI.
_LOADERS["HANSEN_TREECOVER_AGB_PROXY"] = _loader_hansen_proxy
_LOADERS["CHLORIS_AGB_STOCK"] = _loader_chloris
