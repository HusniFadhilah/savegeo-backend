"""Default `system_config` seed rows, ported verbatim from legacy `backend/database.py`
(`DEFAULT_CONFIGS`). Tuple shape: (key, value, value_type, category, label, description, is_public).
"""
from __future__ import annotations

import datetime as dt
import json
import os

from app.core.version import get_product_version
from app.registries.blue_carbon_open_datasets import BLUE_CARBON_OPEN_DATASETS

DEFAULT_CONFIGS: list[tuple[str, str, str, str, str, str, bool]] = [
    ("carbon.bluecarbon_profiles", json.dumps(BLUE_CARBON_OPEN_DATASETS, ensure_ascii=False), "json", "carbon",
     "Katalog Blue Carbon", "Sumber terbuka blue carbon pada katalog pengguna; nilai pool kosong bila sumber tidak memberi angka ringkasan.", False),

    ("analysis.cloud_threshold", os.getenv("DEFAULT_CLOUD_THRESHOLD", "10"), "int", "analysis",
     "Cloud threshold (%)", "Max cloud cover for Sentinel-2 filtering", False),

    ("analysis.carbon_scale", os.getenv("DEFAULT_CARBON_SCALE", "10"), "int", "analysis",
     "Carbon analysis scale (m)", "Spatial resolution for carbon estimation", False),

    ("analysis.veg_scale", os.getenv("DEFAULT_VEG_SCALE", "10"), "int", "analysis",
     "Vegetation analysis scale (m)", "Spatial resolution for vegetation indices", False),

    ("analysis.lc_scale", os.getenv("DEFAULT_LC_SCALE", "10"), "int", "analysis",
     "Land cover scale (m)", "Spatial resolution for land cover", False),

    ("analysis.num_pixels", os.getenv("DEFAULT_NUM_PIXELS", "5000"), "int", "analysis",
     "Sample pixels", "Number of pixels for sampling", False),

    ("analysis.max_pixels", os.getenv("DEFAULT_MAX_PIXELS", "1e13"), "float", "analysis",
     "Max pixels", "Maximum pixels for reduceRegion", False),

    ("year.min", os.getenv("DEFAULT_YEAR_MIN", "2015"), "int", "year",
     "Min year", "Oldest year available", True),

    ("year.max", os.getenv("DEFAULT_YEAR_MAX", str(dt.datetime.now(dt.UTC).year)), "int", "year",
     "Max year", "Latest year available", True),

    ("year.esri_min", os.getenv("ESRI_YEAR_MIN", "2017"), "int", "year",
     "ESRI min year", "First ESRI LC year", True),

    ("year.esri_max", os.getenv("ESRI_YEAR_MAX", "2023"), "int", "year",
     "ESRI max year", "Last ESRI LC year", True),

    ("year.esa_threshold", os.getenv("ESA_THRESHOLD_YEAR", "2021"), "int", "year",
     "ESA threshold year", "Year for ESA v200 vs v100", True),

    ("carbon.vis_min", os.getenv("CARBON_VIS_MIN", "0"), "int", "carbon",
     "Carbon vis min (Mg/ha)", "Min for carbon colormap", False),

    ("carbon.vis_max", os.getenv("CARBON_VIS_MAX", "200"), "int", "carbon",
     "Carbon vis max (Mg/ha)", "Max for carbon colormap", False),

    ("carbon.vis_palette", os.getenv("CARBON_VIS_PALETTE", "440154,414487,2a788e,22a884,7ad151,fde725"), "string", "carbon",
     "Carbon palette", "Comma-separated hex colors", False),

    ("carbon.legend_bins", os.getenv("CARBON_LEGEND_BINS", "6"), "int", "carbon",
     "Carbon legend ranges", "Number of ranges shown in the carbon density legend", True),

    # Per-pool density map styles, configurable by administrators.
    ("carbon.pool.agb.vis_min", "0", "float", "carbon_maps",
     "AGB · Min", "Batas minimum rentang warna densitas AGB dalam Mg C/ha.", False),
    ("carbon.pool.agb.vis_max", "300", "float", "carbon_maps",
     "AGB · Maks", "Batas maksimum rentang warna densitas AGB dalam Mg C/ha.", False),
    ("carbon.pool.agb.vis_palette", "440154,414487,2a788e,22a884,7ad151,fde725", "string", "carbon_maps",
     "AGB · Palet warna", "Ramp berurutan berkontras luminansi tinggi, dari densitas rendah ke tinggi; ramah untuk buta warna parsial.", False),
    ("carbon.pool.agb.map_resolution_m", "30", "string", "carbon_maps",
     "AGB · Grid peta", "Resolusi target layer AGB. Pilih Ikuti referensi untuk memakai resolusi sumber; nilai lebih halus tidak menambah detail sumber.", False),
    ("carbon.pool.bgb.vis_min", "0", "float", "carbon_maps",
     "BGB · Min", "Batas minimum rentang warna densitas BGB dalam Mg C/ha.", False),
    ("carbon.pool.bgb.vis_max", "60", "float", "carbon_maps",
     "BGB · Maks", "Batas maksimum rentang warna densitas BGB dalam Mg C/ha.", False),
    ("carbon.pool.bgb.vis_palette", "00204c,414f79,697777,97935f,c5b54f,ffea46", "string", "carbon_maps",
     "BGB · Palet warna", "Ramp berurutan berkontras luminansi tinggi, dari densitas rendah ke tinggi; ramah untuk buta warna parsial.", False),
    ("carbon.pool.bgb.map_resolution_m", "30", "string", "carbon_maps",
     "BGB · Grid peta", "Resolusi target layer BGB. Pilih Ikuti referensi untuk memakai resolusi sumber; nilai lebih halus tidak menambah detail sumber.", False),
    ("carbon.pool.soc.vis_min", "0", "float", "carbon_maps",
     "SOC · Min", "Batas minimum rentang warna densitas SOC dalam Mg C/ha.", False),
    ("carbon.pool.soc.vis_max", "400", "float", "carbon_maps",
     "SOC · Maks", "Batas maksimum rentang warna densitas SOC dalam Mg C/ha.", False),
    ("carbon.pool.soc.vis_palette", "0d0887,5c01a6,9c179e,cc4778,ed7953,f0f921", "string", "carbon_maps",
     "SOC · Palet warna", "Ramp berurutan berkontras luminansi tinggi, dari densitas rendah ke tinggi; ramah untuk buta warna parsial.", False),
    ("carbon.pool.soc.map_resolution_m", "30", "string", "carbon_maps",
     "SOC · Grid peta", "Resolusi target layer SOC. Pilih Ikuti referensi untuk memakai resolusi sumber; nilai lebih halus tidak menambah detail sumber.", False),
    ("carbon.pool.litter.vis_min", "0", "float", "carbon_maps",
     "Litter · Min", "Batas minimum rentang warna densitas litter dalam Mg C/ha.", False),
    ("carbon.pool.litter.vis_max", "1", "float", "carbon_maps",
     "Litter · Maks", "Batas maksimum rentang warna densitas litter dalam Mg C/ha.", False),
    ("carbon.pool.litter.vis_palette", "000004,420a68,932667,dd513a,fba40a,fcffa4", "string", "carbon_maps",
     "Litter / serasah · Palet warna", "Palet Inferno ungu-merah-kuning dengan kontras luminansi tinggi, dari densitas rendah ke tinggi.", False),
    ("carbon.pool.litter.map_resolution_m", "30", "string", "carbon_maps",
     "Litter / serasah · Grid peta", "Resolusi target layer serasah. Pilih Ikuti referensi untuk memakai resolusi sumber; nilai lebih halus tidak menambah detail sumber.", False),
    ("carbon.pool.deadwood.vis_min", "0", "float", "carbon_maps",
     "Deadwood · Min", "Batas minimum rentang warna densitas deadwood dalam Mg C/ha.", False),
    ("carbon.pool.deadwood.vis_max", "10", "float", "carbon_maps",
     "Deadwood · Maks", "Batas maksimum rentang warna densitas deadwood dalam Mg C/ha.", False),
    ("carbon.pool.deadwood.vis_palette", "000004,3b0f70,8c2981,de4968,fe9f6d,fcfdbf", "string", "carbon_maps",
     "Deadwood / kayu mati · Palet warna", "Palet Magma ungu-ke-krem dengan kontras luminansi tinggi, dari densitas rendah ke tinggi.", False),
    ("carbon.pool.deadwood.map_resolution_m", "30", "string", "carbon_maps",
     "Deadwood / kayu mati · Grid peta", "Resolusi target layer kayu mati. Pilih Ikuti referensi untuk memakai resolusi sumber; nilai lebih halus tidak menambah detail sumber.", False),

    ("carbon.co2_factor", os.getenv("CO2_CONVERSION_FACTOR", "3.67"), "float", "carbon",
     "CO₂ conversion factor", "IPCC C→CO₂ factor", True),

    ("app.allowed_origins", os.getenv("ALLOWED_ORIGINS", "http://localhost:5500,http://localhost:3000"), "string", "app",
     "Allowed CORS origins", "Comma-separated origins", False),

    ("app.region_api_base", os.getenv("REGION_API_BASE_URL", "https://api.sp3stab.id/api/en"), "string", "app",
     "Region API base URL", "External region data API", False),

    ("app.esri_collection_id", os.getenv("ESRI_COLLECTION_ID", "projects/sat-io/open-datasets/landcover/ESRI_Global-LULC_10m_TS"), "string", "app",
     "ESRI collection ID", "GEE asset ID", False),

    ("app.name", os.getenv("APP_NAME", "GeoMoka Platform"), "string", "app",
     "Platform name", "Shown in UI", True),

    ("app.version", get_product_version(), "string", "app",
     "Platform version", "", True),

    # -- Raw satellite imagery providers (credentials are write-only in admin) --
    ("imagery.planet.stac_url", os.getenv("PLANET_STAC_URL", ""), "string", "satellite",
     "Planet STAC URL", "Catalog URL atau endpoint search STAC Planet", False),
    ("imagery.planet.collection", os.getenv("PLANET_STAC_COLLECTION", ""), "string", "satellite",
     "Planet STAC collection", "ID koleksi Planet yang dapat diakses akun", False),
    ("imagery.planet.api_key", os.getenv("PLANET_API_KEY", ""), "string", "satellite",
     "Planet API key", "Credential Planet; ditampilkan sebagai status saja", False),
    ("imagery.planet.auth_scheme", os.getenv("PLANET_AUTH_SCHEME", "basic"), "string", "satellite",
     "Planet auth scheme", "Metode autentikasi: basic, bearer, atau none", False),
    ("imagery.vantor.stac_url", os.getenv("VANTOR_STAC_URL", ""), "string", "satellite",
     "Vantor STAC URL", "Catalog URL atau endpoint search STAC Vantor", False),
    ("imagery.vantor.collection", os.getenv("VANTOR_STAC_COLLECTION", ""), "string", "satellite",
     "Vantor STAC collection", "ID koleksi Vantor/Maxar yang dapat diakses akun", False),
    ("imagery.vantor.api_token", os.getenv("VANTOR_API_TOKEN", ""), "string", "satellite",
     "Vantor API token", "Credential Vantor; ditampilkan sebagai status saja", False),
    ("imagery.vantor.auth_scheme", os.getenv("VANTOR_AUTH_SCHEME", "bearer"), "string", "satellite",
     "Vantor auth scheme", "Metode autentikasi: basic, bearer, atau none", False),
    ("imagery.iceye.stac_url", os.getenv("ICEYE_STAC_URL", ""), "string", "satellite",
     "ICEYE STAC URL", "Catalog URL atau endpoint search STAC ICEYE", False),
    ("imagery.iceye.collection", os.getenv("ICEYE_STAC_COLLECTION", ""), "string", "satellite",
     "ICEYE STAC collection", "ID koleksi ICEYE yang dapat diakses akun", False),
    ("imagery.iceye.api_token", os.getenv("ICEYE_API_TOKEN", ""), "string", "satellite",
     "ICEYE API token", "Credential ICEYE; ditampilkan sebagai status saja", False),
    ("imagery.iceye.auth_scheme", os.getenv("ICEYE_AUTH_SCHEME", "bearer"), "string", "satellite",
     "ICEYE auth scheme", "Metode autentikasi: basic, bearer, atau none", False),
    ("imagery.oneatlas.api_key", os.getenv("ONEATLAS_API_KEY", ""), "string", "satellite",
     "Airbus OneAtlas API key", "Credential Airbus OneAtlas; ditampilkan sebagai status saja", False),
    ("imagery.oneatlas.workspace_id", os.getenv("ONEATLAS_WORKSPACE_ID", ""), "string", "satellite",
     "Airbus OneAtlas workspace", "Workspace ID untuk pencarian akun Airbus", False),
    ("imagery.blacksky.api_contract_reference", os.getenv("BLACKSKY_SPECTRA_API_CONTRACT_REFERENCE", ""), "string", "satellite",
     "BlackSky API contract reference", "Referensi kontrak API pelanggan; tidak mengaktifkan konektor", False),
    ("imagery.blacksky.credential", os.getenv("BLACKSKY_SPECTRA_CREDENTIAL", ""), "string", "satellite",
     "BlackSky credential", "Credential placeholder; konektor tetap nonaktif tanpa kontrak API resmi", False),

    # -- Transactional email / SMTP --
    ("mail.mailer", os.getenv("MAIL_MAILER", "smtp"), "string", "mail",
     "MAIL_MAILER", "Transport email transaksional; saat ini hanya smtp yang didukung.", False),
    ("mail.host", os.getenv("MAIL_HOST", "smtp.hostinger.com"), "string", "mail",
     "MAIL_HOST", "Host SMTP, misalnya smtp.example.com.", False),
    ("mail.port", os.getenv("MAIL_PORT", "587"), "int", "mail",
     "MAIL_PORT", "Port SMTP; 587 umum dipakai bersama STARTTLS.", False),
    ("mail.username", os.getenv("MAIL_USERNAME", "info@belajardisini.my.id"), "string", "mail",
     "MAIL_USERNAME", "Akun untuk autentikasi SMTP.", False),
    ("mail.password", os.getenv("MAIL_PASSWORD", ""), "string", "mail",
     "MAIL_PASSWORD", "Password SMTP write-only; disimpan terenkripsi dengan keyring server.", False),
    ("mail.encryption", os.getenv("MAIL_ENCRYPTION", "tls"), "string", "mail",
     "MAIL_ENCRYPTION", "Pilih tls (STARTTLS) atau ssl; koneksi tanpa enkripsi ditolak.", False),
    ("mail.from_address", os.getenv("MAIL_FROM_ADDRESS", "info@belajardisini.my.id"), "string", "mail",
     "MAIL_FROM_ADDRESS", "Alamat pengirim yang tampil pada email transaksional.", False),
    ("mail.from_name", os.getenv("MAIL_FROM_NAME", "${APP_NAME}"), "string", "mail",
     "MAIL_FROM_NAME", "Nama pengirim; ${APP_NAME} memakai nama aplikasi.", False),

    # -- ArcGIS connection --
    ("arcgis.enabled", os.getenv("ARCGIS_ENABLED", "false"), "bool", "arcgis",
     "Enable ArcGIS", "Allow ArcGIS REST services in the application", False),

    ("arcgis.portal_url", os.getenv("ARCGIS_PORTAL_URL", "https://www.arcgis.com"), "string", "arcgis",
     "ArcGIS portal URL", "ArcGIS Online or organization portal base URL", False),

    ("arcgis.auth_mode", os.getenv("ARCGIS_AUTH_MODE", "none"), "string", "arcgis",
     "ArcGIS authentication mode", "Use public access or an API key", False),

    ("arcgis.api_key", os.getenv("ARCGIS_API_KEY", ""), "string", "arcgis",
     "ArcGIS API key", "Write-only ArcGIS API key used by server-side REST requests", False),

    ("arcgis.request_timeout", os.getenv("ARCGIS_REQUEST_TIMEOUT", "30"), "int", "arcgis",
     "ArcGIS request timeout", "Maximum ArcGIS REST request time in seconds", False),

    # -- Map providers --
    ("maps.carto_api_key", os.getenv("CARTO_API_KEY", ""), "string", "maps",
     "CARTO Basemaps API Key", "Key CARTO untuk tile basemap Positron dan Dark Matter", False),

    # -- AI controller --
    ("ai.provider", os.getenv("AI_PROVIDER", "anthropic"), "string", "ai",
     "AI Provider", "Provider aktif: anthropic | openai | openrouter | deepseek | gemini | ollama | opencode", False),

    ("ai.model", os.getenv("AI_MODEL", ""), "string", "ai",
     "Model", "Nama model (kosong = default provider)", False),

    ("ai.anthropic_api_key", os.getenv("ANTHROPIC_API_KEY", ""), "string", "ai",
     "Anthropic API Key", "sk-ant-... dari console.anthropic.com", False),

    ("ai.openai_api_key", os.getenv("OPENAI_API_KEY", ""), "string", "ai",
     "OpenAI API Key", "sk-... dari platform.openai.com", False),

    ("ai.openrouter_api_key", os.getenv("OPENROUTER_API_KEY", ""), "string", "ai",
     "OpenRouter API Key", "sk-or-... dari openrouter.ai", False),

    ("ai.deepseek_api_key", os.getenv("DEEPSEEK_API_KEY", ""), "string", "ai",
     "DeepSeek API Key", "sk-... dari platform.deepseek.com", False),

    ("ai.gemini_api_key", os.getenv("GEMINI_API_KEY", ""), "string", "ai",
     "Gemini API Key", "AIza... dari aistudio.google.com", False),

    ("ai.custom_base_url", os.getenv("AI_CUSTOM_BASE_URL", ""), "string", "ai",
     "Custom Base URL", "Override base URL untuk provider openai-compatible lainnya", False),

    ("ai.ollama_base_url", os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434/v1"), "string", "ai",
     "Ollama Base URL", "URL OpenAI-compatible Ollama lokal; gunakan /v1 pada akhir URL", False),

    ("ai.fallback_provider", os.getenv("AI_FALLBACK_PROVIDER", ""), "string", "ai",
     "Provider Cadangan", "Dipakai otomatis bila provider utama tidak tersedia (harus ada di Model Diizinkan). Kosong = nonaktif", False),

    ("ai.fallback_model", os.getenv("AI_FALLBACK_MODEL", ""), "string", "ai",
     "Model Cadangan", "Model untuk provider cadangan", False),

    ("ai.allowed_models", os.getenv("AI_ALLOWED_MODELS", ""), "string", "ai",
     "Model Diizinkan (JSON)",
     'Daftar pilihan untuk pengguna chatbot, mis. [{"provider":"ollama","model":"qwen3:8b"}]. Kosong = hanya model default admin', False),

    ("ai.opencode_base_url", os.getenv("OPENCODE_BASE_URL", "http://localhost:4096/v1"), "string", "ai",
     "OpenCode Base URL", "URL OpenAI-compatible OpenCode lokal", False),

    # -- Rate limiting --
    ("ai.rate_limit_rpm", os.getenv("AI_RATE_LIMIT_RPM", "10"), "int", "ai",
     "Rate Limit (req/menit)", "Maks permintaan AI per menit per pengguna (0 = tidak dibatasi)", True),

    ("ai.rate_limit_daily", os.getenv("AI_RATE_LIMIT_DAILY", "200"), "int", "ai",
     "Rate Limit (req/hari)", "Maks permintaan AI per hari per pengguna (0 = tidak dibatasi)", True),

    ("ai.rate_limit_max_chars", os.getenv("AI_RATE_LIMIT_MAX_CHARS", "4000"), "int", "ai",
     "Maks Karakter Pesan", "Panjang maksimum pesan + konteks yang dikirim ke AI", True),

    ("ai.rate_limit_max_file_mb", os.getenv("AI_RATE_LIMIT_MAX_FILE_MB", "5"), "int", "ai",
     "Maks Ukuran File (MB)", "Ukuran maksimum file/foto yang bisa diupload ke chatbot", True),

    ("ai.daily_budget_usd", os.getenv("AI_DAILY_BUDGET_USD", "0"), "float", "ai",
     "Plafon Biaya AI Harian (USD)", "Plafon global harian untuk panggilan AI berbayar. Nilai 0 memblokir provider berbayar; model gratis yang dikenali dan Ollama/OpenCode lokal tetap tersedia.", False),

    ("ai.model_pricing_json", os.getenv("AI_MODEL_PRICING_JSON", "{}"), "json", "ai",
     "Harga Model AI (JSON)", 'Harga USD per satu juta token, berdasarkan provider:model. Contoh: {"openai:gpt-4o":{"input_per_million_usd":2.5,"output_per_million_usd":10}}. Harga perlu diperbarui sesuai tarif akun/provider.', False),

    # -- Crop Monitoring risk score weights (must sum to 1.0; admin-editable,
    # never hardcoded in crop_monitoring_service - see _risk_score()) --
    ("crop_risk.weight_vegetation", "0.30", "float", "crop_monitoring",
     "Bobot: Anomali Vegetasi", "Kontribusi anomali NDVI terhadap Crop Risk Score", True),

    ("crop_risk.weight_moisture", "0.20", "float", "crop_monitoring",
     "Bobot: Kelembapan", "Kontribusi defisit curah hujan terhadap Crop Risk Score", True),

    ("crop_risk.weight_weather", "0.20", "float", "crop_monitoring",
     "Bobot: Cuaca", "Kontribusi peringatan cuaca (hari kering/heat stress) terhadap Crop Risk Score", True),

    ("crop_risk.weight_flood", "0.15", "float", "crop_monitoring",
     "Bobot: Banjir", "Kontribusi luas area tergenang terhadap Crop Risk Score", True),

    ("crop_risk.weight_growth_anomaly", "0.15", "float", "crop_monitoring",
     "Bobot: Anomali Fase Pertumbuhan", "Kontribusi anomali fase pertumbuhan terhadap Crop Risk Score (belum aktif di V1)", True),
]

# Keys with these suffixes are treated as secrets: masked on GET, write-only on PUT
# (empty-value PUT is a no-op so a masked GET->PUT roundtrip can't accidentally wipe them).
SECRET_KEY_SUFFIXES = ("_api_key", ".api_key", "_secret", "_password", ".password", "_token", "_credential", "_private_key", "_secret_key", "_api_secret")


def is_secret_key(key: str) -> bool:
    return any(key.endswith(suffix) for suffix in SECRET_KEY_SUFFIXES)


def is_sensitive_config_key(key: str) -> bool:
    """Treat API key-pool entries as secrets even though their names are generic."""
    return is_secret_key(key) or key.startswith("ai.backup_keys.")
