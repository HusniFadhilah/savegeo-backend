"""Application settings, sourced from environment variables / .env.

Mirrors the legacy Flask `app.config` defaults (see backend/app.py lines ~40-90)
but centralizes them via pydantic-settings instead of scattering `os.environ.get`
calls through route handlers.
"""

from __future__ import annotations

import secrets
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True)

    # --- App ---
    app_env: Literal["development", "test", "staging", "production"] = "development"
    debug: bool = False
    api_prefix: str = "/api"
    port: int = 8086
    app_name: str = "SAVEGEO"
    # Separate credentials for interactive API documentation. Empty values
    # leave documentation closed without affecting the API itself.
    api_docs_username: str = ""
    api_docs_password: SecretStr = SecretStr("")
    analysis_queue_backend: Literal["auto", "postgres", "inline"] = "auto"
    frontend_base_url: str = "http://localhost:5501"

    # --- Database ---
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"

    # --- Supabase ---
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_gee_credentials_bucket: str = "gee-credentials"
    secret_encryption_keys: SecretStr = SecretStr("")
    secret_encryption_active_key_id: str = ""
    credential_allow_legacy_plaintext_read: bool = True
    mfa_require_privileged_admins: bool | None = None
    # Pre-created bucket writable by the configured Earth Engine identity.
    gee_export_bucket: str = ""

    # --- JWT ---
    # Production must provide a stable secret through the environment/secret
    # manager. Development can still receive an ephemeral secret so a local
    # checkout works without creating a credential file.
    jwt_secret_key: str = ""
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440
    password_reset_token_expire_minutes: int = 30
    # Browser sessions use HttpOnly cookies. Secure is forced for production
    # below, while local HTTP development remains usable with Secure=false.
    auth_cookie_secure: bool | None = None
    auth_cookie_samesite: str = "lax"
    csrf_protection_enabled: bool = True
    allow_user_registration: bool = False
    rate_limit_requests_per_minute: int = 120
    # Boundary lookups are bursty (AOI selection and map overlays load several
    # regions together); isolate these read-only calls from analysis/API quota.
    rate_limit_region_requests_per_minute: int = 300
    trusted_proxy_cidrs: str = ""
    # Viewport raster requests are numerous and should not consume the budget
    # reserved for JSON/API operations such as hotspot region statistics.
    rate_limit_map_tiles_per_minute: int = 600
    # Credential brute-force and reset-email throttles (0 disables a limit).
    # Counted per worker within a sliding window; see app/core/auth_throttle.py.
    auth_throttle_window_seconds: int = 900
    login_failures_per_account: int = 10
    login_failures_per_ip: int = 50
    password_reset_requests_per_account: int = 3
    password_reset_requests_per_ip: int = 20

    # --- Mail / SMTP ---
    mail_mailer: str = "smtp"
    mail_host: str = ""
    mail_port: int = 587
    mail_username: str = ""
    mail_password: str = ""
    mail_encryption: str = "tls"
    mail_from_address: str = ""
    mail_from_name: str = ""

    # --- CORS ---
    allowed_origins: str = "http://localhost:5500,http://localhost:3000,http://localhost:5501,https://savegeo.len.co.id,https://begeo.len.co.id"

    # --- Apple MapKit JS (Apple satellite basemap) ---
    # Credentials of a MapKit JS key from the Apple Developer portal. The .p8
    # private key stays on the server; browsers only receive short-lived,
    # origin-bound tokens from /api/maps/apple-mapkit/token.
    apple_mapkit_team_id: str = ""
    apple_mapkit_key_id: str = ""
    # PEM text (literal "\n" sequences are accepted) or a path to the .p8 file.
    apple_mapkit_private_key: str = ""
    apple_mapkit_private_key_file: str = ""
    apple_mapkit_token_ttl_seconds: int = 1800

    # --- GEE fallback (used only if no active DB credential row exists) ---
    gee_service_account: str = ""
    gee_key_file: str = ""
    gee_project_id: str = ""
    gee_allow_legacy_plaintext_file_fallback: bool | None = None

    # --- Local storage ---
    upload_dir: str = "./var/uploads"
    model_dir: str = "./var/saved_models"
    model_staging_dir: str = "./var/model-staging"
    # JSON object mapping release key IDs to base64-encoded raw Ed25519 public keys.
    # The private signing keys belong to the trusted build/release system only.
    model_release_public_keys_json: str = "{}"
    # Carbon results include temporary Earth Engine map IDs; keep their cache
    # shorter than the documented few-hour lifetime of those IDs.
    carbon_gee_cache_ttl_seconds: int = 3600
    carbon_local_cache_ttl_seconds: int = 21600
    # IBM Granite geospatial biomass is available when the optional TerraTorch
    # runtime is installed. Official assets are fetched on first use unless
    # explicit server-side paths are configured below.
    ibm_granite_biomass_enabled: bool = True
    ibm_granite_biomass_checkpoint_path: str = ""
    ibm_granite_biomass_config_path: str = ""
    ibm_granite_biomass_checkpoint_sha256: str = ""
    # Self-hosted disaster-imagery rasters (e.g. commercial GeoTIFFs not in the
    # public GEE catalog) served as XYZ tiles by app/services/local_tile_service.py -
    # chosen specifically to avoid needing a billed GCS bucket for GEE asset
    # ingestion (see savegeo/backend/docs/ntt-earthquake-integration-prompt.md).
    disaster_raster_dir: str = "./var/disaster_rasters"

    # --- Copernicus Data Space Ecosystem (GeoSave Engine STAC ingestion) ---
    # Public STAC metadata can be searched anonymously, but pixel assets expose
    # authenticated S3 / OIDC HTTPS hrefs. Put a short-lived CDSE bearer token
    # here, or configure AWS_* credentials in the process environment for S3.
    copernicus_cdse_access_token: str = ""

    # --- Licensed commercial EO providers (server-side only) ---
    # These are intentionally backend-only.  The STAC URL may point to the
    # provider catalog or its /search endpoint; credentials never enter the
    # browser bundle or the imagery scene payload.
    planet_stac_url: str = ""
    planet_stac_collection: str = ""
    planet_api_key: str = ""
    planet_auth_scheme: str = "basic"
    vantor_stac_url: str = ""
    vantor_stac_collection: str = ""
    vantor_api_token: str = ""
    vantor_auth_scheme: str = "bearer"
    iceye_stac_url: str = ""
    iceye_stac_collection: str = ""
    iceye_api_token: str = ""
    iceye_auth_scheme: str = "bearer"
    # Airbus OneAtlas Data uses its documented API-key-to-bearer-token flow.
    # The private workspace id is intentionally required for account-scoped
    # search; preview rights are checked on each provider result.
    oneatlas_api_key: str = ""
    oneatlas_workspace_id: str = ""
    # BlackSky Spectra remains a visible, blocked catalog entry until SAVEGEO
    # receives its customer API contract. These placeholders do not activate
    # a connector or make outbound requests.
    blacksky_spectra_api_contract_reference: str = ""
    blacksky_spectra_credential: str = ""
    commercial_imagery_timeout_seconds: int = 30

    # --- Chloris carbon stock integration ---
    # Do not store Chloris username/password here. Use API credentials from the
    # Chloris profile page, or configure a direct dataPath/download URL.
    chloris_base_url: str = "https://app.chloris.earth"
    chloris_organization_id: str = ""
    chloris_reporting_unit_id: str = ""
    chloris_id_token: str = ""
    chloris_refresh_token: str = ""
    chloris_data_path: str = ""
    chloris_stock_url: str = ""
    chloris_agb_stock_url: str = ""
    chloris_stock_2024_url: str = ""
    chloris_stock_2025_url: str = ""
    chloris_stock_url_template: str = ""
    chloris_stock_years: str = ""
    chloris_stock_year: int | None = None
    chloris_stock_resolution_m: float = 30.0

    # --- Region API ---
    region_api_base_url: str = "https://api.sp3stab.id/api/en"
    # Persistent cache for global geoBoundaries country/subnational layers.
    # Empty stores it beside UPLOAD_DIR under the mounted /app/var volume.
    global_boundary_cache_dir: str = ""

    # --- Disaster adapters ---
    bmkg_cap_url: str = "https://www.bmkg.go.id/alerts/nowcast/id"
    nasa_firms_map_key: str = ""
    nasa_firms_base_url: str = "https://firms.modaps.eosdis.nasa.gov"
    nasa_firms_cache_ttl_seconds: int = 900
    nasa_firms_request_timeout_seconds: int = 20
    nasa_firms_max_day_range: int = 7
    # CAMS credentials are server-only. Data requests remain disabled until
    # the ADS licence is accepted and a provider ingestion path is validated.
    cams_ads_api_url: str = "https://ads.atmosphere.copernicus.eu/api"
    cams_ads_api_key: str = ""
    cams_ads_terms_accepted: bool = False
    cams_archive_dir: str = "./var/cams/archive"
    inarisk_wms_url: str = ""
    inarisk_wms_layers: str = ""
    inarisk_tile_url: str = ""
    demnas_wms_url: str = ""
    demnas_wms_layers: str = ""
    demnas_tile_url: str = ""
    demnas_ee_asset: str = ""
    carto_api_key: str = ""

    # --- ArcGIS ---
    arcgis_enabled: bool = True
    arcgis_portal_url: str = "https://www.arcgis.com"
    arcgis_auth_mode: str = "none"
    arcgis_api_key: str = ""
    arcgis_request_timeout: int = 30

    # --- Agentic AI ---
    ai_provider: str = "anthropic"
    ai_model: str = ""
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    openrouter_api_key: str = ""
    deepseek_api_key: str = ""
    gemini_api_key: str = ""
    ollama_base_url: str = "http://host.docker.internal:11434/v1"
    opencode_base_url: str = "http://localhost:4096/v1"

    # --- Analysis defaults (ported from legacy app.config, overridable via system_config table) ---
    default_cloud_threshold: int = 40
    default_carbon_scale: int = 10
    default_vegetation_scale: int = 10
    default_landcover_scale: int = 30
    landcover_model_config_path: str = "var/landcover-models.json"
    max_pixels: int = 1_000_000_000
    carbon_co2_factor: float = 3.6667  # 44/12
    carbon_vis_min: float = 0
    carbon_vis_max: float = 200
    carbon_vis_palette: str = "440154,414487,2a788e,22a884,7ad151,fde725"
    carbon_legend_bins: int = 6
    # On-disk cache for remote COG map tiles. Empty uses a sibling directory
    # next to upload_dir so containers can mount it as a persistent volume.
    carbon_tile_cache_dir: str = ""
    carbon_tile_cache_ttl_seconds: int = 86_400
    # Avoid hundreds of remote COG opens for world-scale z0-z2 tiles. The
    # frontend will request a detailed tile once the user zooms into an AOI.
    carbon_tile_max_source_tiles: int = 32
    carbon_dataset_health_ttl_seconds: int = 900

    @field_validator("app_env", mode="before")
    @classmethod
    def normalize_environment(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip().lower()
            return {"prod": "production", "release": "production", "dev": "development", "testing": "test"}.get(normalized, normalized)
        return value

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def validate_proxy_networks(cls, value: str) -> str:
        from ipaddress import ip_network
        for entry in value.split(","):
            if entry.strip():
                ip_network(entry.strip(), strict=False)
        return value

    @field_validator("chloris_stock_year", mode="before")
    @classmethod
    def empty_chloris_stock_year(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("debug", mode="before")
    @classmethod
    def parse_debug(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"release", "prod", "production"}:
                return False
            if normalized in {"dev", "development"}:
                return True
        return value

    @model_validator(mode="after")
    def require_production_secrets(self) -> Settings:
        if self.gee_allow_legacy_plaintext_file_fallback is None:
            self.gee_allow_legacy_plaintext_file_fallback = self.app_env in {"development", "test"}
        if self.app_env in {"production", "staging"}:
            if self.gee_allow_legacy_plaintext_file_fallback:
                raise ValueError("Plaintext Earth Engine key-file fallback is disabled in hosted environments")
            key = self.jwt_secret_key
            repeated = any(key == (key[:n] * (len(key) // n + 1))[:len(key)] for n in range(1, 17)) if key else True
            if len(key) < 64 or len(set(key)) < 12 or repeated or key.startswith(("eyJ", "pk.", "sk.")):
                raise ValueError("JWT_SECRET_KEY must be an independent random secret of at least 64 characters in production")
            for name, value in self.model_dump().items():
                if name != "jwt_secret_key" and isinstance(value, str) and value == key:
                    raise ValueError("JWT_SECRET_KEY must not reuse another configuration credential")
        if not self.jwt_secret_key:
            self.jwt_secret_key = secrets.token_urlsafe(48)
        if self.auth_cookie_samesite.lower() not in {"lax", "strict", "none"}:
            raise ValueError("AUTH_COOKIE_SAMESITE must be lax, strict, or none")
        if self.app_env.lower() in {"prod", "production", "staging"}:
            if self.debug:
                raise ValueError("DEBUG must be false outside local development")
            database = urlsplit(self.database_url)
            if not database.hostname or database.username in {None, "postgres", "root"}:
                raise ValueError("DATABASE_URL must use a configured non-superuser application role")
            if not self.allowed_origins_list or any(urlsplit(origin).scheme != "https" or urlsplit(origin).hostname in {None, "localhost", "127.0.0.1", "::1"} for origin in self.allowed_origins_list):
                raise ValueError("Production CORS origins must use explicit HTTPS hosts")
            if self.auth_cookie_secure is False or not self.csrf_protection_enabled:
                raise ValueError("Production requires Secure session cookies and CSRF protection")
            if "*" in self.allowed_origins_list:
                raise ValueError("Production CORS origins must be explicit")
        if self.auth_cookie_samesite.lower() == "none" and not self.session_cookie_secure:
            raise ValueError("SameSite=None requires Secure session cookies")
        return self

    @property
    def session_cookie_secure(self) -> bool:
        """Use Secure cookies automatically outside local development."""
        if self.auth_cookie_secure is not None:
            return self.auth_cookie_secure
        return self.app_env.lower() in {"prod", "production", "staging"}

    @property
    def privileged_mfa_required(self) -> bool:
        if self.mfa_require_privileged_admins is not None:
            return self.mfa_require_privileged_admins
        # MFA can be required per account by a superadmin. Do not silently
        # impose a production-only policy when the operator has not configured
        # one explicitly.
        return False

    @property
    def allowed_origins_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    @property
    def upload_path(self) -> Path:
        p = Path(self.upload_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def model_path(self) -> Path:
        p = Path(self.model_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def model_staging_path(self) -> Path:
        p = Path(self.model_staging_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def granite_prediction_path(self) -> Path:
        p = self.upload_path / "granite_biomass_predictions"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def disaster_raster_path(self) -> Path:
        p = Path(self.disaster_raster_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p


def _register_settings_secrets(settings: Settings) -> None:
    """Credentials held in settings are removed from log lines by value, not only by shape (finding M-3)."""
    from pydantic import SecretStr

    from app.core import logging_security

    for name in type(settings).model_fields:
        if not logging_security.looks_secret(name):
            continue
        value = getattr(settings, name, None)
        logging_security.register_secrets(value.get_secret_value() if isinstance(value, SecretStr) else value)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    _register_settings_secrets(settings)
    return settings

