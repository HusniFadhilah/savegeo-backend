"""`system_config` read/write with a 30s in-process TTL cache.

Replaces the legacy Flask pattern of mutating global `app.config` on every admin
config change (`_sync_config_from_db` / `_reload_app_config` in the old app.py /
admin_routes.py). Here, routes read through `get_setting()` / `get_all_settings()`
which self-refresh every `_CFG_TTL` seconds; `invalidate()` is called right after
an admin PUT/reset so changes are visible immediately without waiting for the TTL.
"""
from __future__ import annotations

import json
import math
import re
import time

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.default_configs import DEFAULT_CONFIGS, RETIRED_CONFIG_KEYS, is_sensitive_config_key, is_secret_key
from app.db.models.system_config import SystemConfig

_cache: dict[str, object] = {}
_cache_ts: float = 0.0
_CFG_TTL = 30.0
AI_SECRET_DISABLED_SENTINEL = "__SAVEGEO_AI_SECRET_DISABLED__"
_AI_PRIMARY_SECRET_KEYS = {
    "ai.anthropic_api_key",
    "ai.openai_api_key",
    "ai.openrouter_api_key",
    "ai.deepseek_api_key",
    "ai.gemini_api_key",
    "ai.opencode_api_key",
}
_CARBON_POOL_STYLE_KEY = re.compile(r"^carbon\.pool\.(agb|bgb|soc|litter|deadwood)\.(vis_min|vis_max|vis_palette)$")
_CARBON_POOL_MAP_RESOLUTION_KEY = re.compile(r"^carbon\.pool\.(agb|bgb|soc|litter|deadwood)\.map_resolution_m$")
_CARBON_POOLS = ("agb", "bgb", "soc", "litter", "deadwood")
CARBON_POOL_MAP_RESOLUTION_OPTIONS = (30, 60, 100, 250, 300, 500, 1000)


def _refresh(db: Session) -> None:
    global _cache, _cache_ts
    rows = db.query(SystemConfig).all()
    # Cache typed values rather than ORM instances: request-scoped sessions
    # close after each route, so retaining rows here can detach them before a
    # later request reads a value.
    _cache = {row.key: row.typed_value() for row in rows}
    _cache_ts = time.time()


def invalidate() -> None:
    global _cache_ts
    _cache_ts = 0.0


def _ensure_fresh(db: Session) -> None:
    if time.time() - _cache_ts >= _CFG_TTL or not _cache:
        _refresh(db)


def get_setting(db: Session, key: str, default=None):
    _ensure_fresh(db)
    return _cache.get(key, default)


def get_all_settings(db: Session, category: str | None = None) -> list[SystemConfig]:
    ensure_default_settings(db)
    query = db.query(SystemConfig)
    if category:
        query = query.filter(SystemConfig.category == category)
    return [row for row in query.all() if row.key not in RETIRED_CONFIG_KEYS]


def ensure_default_settings(db: Session) -> int:
    """Add newly introduced defaults without overwriting admin-managed values."""
    existing_keys = {key for (key,) in db.query(SystemConfig.key).all()}
    created = 0
    for key, value, value_type, category, label, description, is_public in DEFAULT_CONFIGS:
        if key in existing_keys:
            continue
        db.add(SystemConfig(
            key=key,
            value=value,
            value_type=value_type,
            category=category,
            label=label,
            description=description,
            is_public=is_public,
        ))
        created += 1
    if created:
        db.commit()
        invalidate()
    return created


def mask_config_dict(cfg: SystemConfig) -> dict:
    data = cfg.to_dict()
    if is_sensitive_config_key(cfg.key):
        is_configured = bool(cfg.value) and cfg.value != AI_SECRET_DISABLED_SENTINEL
        data.pop("value", None)
        data.pop("raw_value", None)
        data["is_secret"] = True
        data["is_configured"] = is_configured
    return data


def upsert_setting(db: Session, key: str, value, updated_by: int | None = None) -> SystemConfig:
    row = db.query(SystemConfig).filter_by(key=key).first()
    if row is None:
        # Unknown key — infer defaults from DEFAULT_CONFIGS if present, else generic string config.
        defaults = next((c for c in DEFAULT_CONFIGS if c[0] == key), None)
        row = SystemConfig(
            key=key,
            value_type=defaults[2] if defaults else "string",
            category=defaults[3] if defaults else "general",
            label=defaults[4] if defaults else None,
            description=defaults[5] if defaults else None,
            is_public=defaults[6] if defaults else False,
        )
        db.add(row)

    # Secrets: an empty incoming value is a no-op (prevents a masked GET -> PUT
    # roundtrip in the admin UI from silently wiping a configured secret).
    if is_secret_key(key) and (value is None or value == ""):
        return row

    row.value = str(value) if not isinstance(value, str) else value
    row.updated_by = updated_by
    db.commit()
    db.refresh(row)
    invalidate()
    return row


def clear_secret_setting(db: Session, key: str, updated_by: int | None = None) -> SystemConfig:
    """Explicitly clear a secret; kept separate from blank-value PUT no-ops."""
    if not is_sensitive_config_key(key):
        raise ValueError("Only secret configuration values can be explicitly cleared")
    row = db.query(SystemConfig).filter_by(key=key).first()
    if row is None:
        defaults = next((config for config in DEFAULT_CONFIGS if config[0] == key), None)
        row = SystemConfig(
            key=key,
            value_type=defaults[2] if defaults else "string",
            category=defaults[3] if defaults else "general",
            label=defaults[4] if defaults else None,
            description=defaults[5] if defaults else None,
            is_public=False,
        )
        db.add(row)
    row.value = ""
    row.updated_by = updated_by
    db.commit()
    db.refresh(row)
    invalidate()
    return row


def disable_ai_primary_secret(db: Session, key: str, updated_by: int | None = None) -> SystemConfig:
    """Clear a primary AI key and suppress the matching deployment env fallback."""
    if key not in _AI_PRIMARY_SECRET_KEYS:
        raise ValueError("Unsupported AI primary API key")
    row = db.query(SystemConfig).filter_by(key=key).first()
    if row is None:
        defaults = next((config for config in DEFAULT_CONFIGS if config[0] == key), None)
        row = SystemConfig(
            key=key,
            value_type=defaults[2] if defaults else "string",
            category=defaults[3] if defaults else "ai",
            label=defaults[4] if defaults else None,
            description=defaults[5] if defaults else None,
            is_public=False,
        )
        db.add(row)
    row.value = AI_SECRET_DISABLED_SENTINEL
    row.updated_by = updated_by
    db.commit()
    db.refresh(row)
    invalidate()
    return row


def get_analysis_defaults(db: Session) -> dict:
    """Resolve GEE analysis defaults (cloud threshold, scales, carbon vis params,
    CO2 factor, max pixels) from `system_config` - the table admins actually edit
    via PUT /api/admin/config - falling back to `app.core.config.Settings` (env
    vars) only if a DB row is somehow missing.

    Previously the analysis services (carbon/vegetation/landcover/download)
    read these directly from `Settings`, which meant an admin editing
    "Carbon vis min/max" or "Cloud threshold (%)" in the admin panel had no
    effect on actual analysis runs - the DB write succeeded but nothing ever
    read it back. This function is the fix: it is the single place analysis
    code should get these values from.
    """
    settings = get_settings()
    palette_raw = get_setting(db, "carbon.vis_palette", settings.carbon_vis_palette)
    config_defaults = {entry[0]: entry[1] for entry in DEFAULT_CONFIGS}
    pool_visualization = {}
    pool_map_resolution: dict[str, int | str] = {}
    for pool in _CARBON_POOLS:
        prefix = f"carbon.pool.{pool}"
        min_raw = get_setting(db, f"{prefix}.vis_min", config_defaults[f"{prefix}.vis_min"])
        max_raw = get_setting(db, f"{prefix}.vis_max", config_defaults[f"{prefix}.vis_max"])
        pool_palette_raw = get_setting(db, f"{prefix}.vis_palette", config_defaults[f"{prefix}.vis_palette"])
        try:
            vis_min, vis_max = float(min_raw), float(max_raw)
        except (TypeError, ValueError):
            vis_min = float(config_defaults[f"{prefix}.vis_min"])
            vis_max = float(config_defaults[f"{prefix}.vis_max"])
        if not math.isfinite(vis_min) or not math.isfinite(vis_max) or vis_min < 0 or vis_max <= vis_min:
            vis_min = float(config_defaults[f"{prefix}.vis_min"])
            vis_max = float(config_defaults[f"{prefix}.vis_max"])
        palette = pool_palette_raw.split(",") if isinstance(pool_palette_raw, str) else list(pool_palette_raw or [])
        palette = [str(color).strip().lstrip("#") for color in palette if str(color).strip()]
        if not 2 <= len(palette) <= 12 or any(not re.fullmatch(r"[0-9a-fA-F]{6}", color) for color in palette):
            palette = config_defaults[f"{prefix}.vis_palette"].split(",")
        pool_visualization[pool] = {"min": vis_min, "max": vis_max, "palette": palette}
        map_resolution_raw = str(get_setting(
            db,
            f"{prefix}.map_resolution_m",
            config_defaults[f"{prefix}.map_resolution_m"],
        )).strip().lower()
        if map_resolution_raw == "reference":
            pool_map_resolution[pool] = "reference"
        else:
            try:
                map_resolution = int(map_resolution_raw)
            except (TypeError, ValueError):
                map_resolution = 30
            pool_map_resolution[pool] = map_resolution if map_resolution in CARBON_POOL_MAP_RESOLUTION_OPTIONS else 30

    return {
        "cloud_threshold": int(get_setting(db, "analysis.cloud_threshold", settings.default_cloud_threshold)),
        "carbon_scale": int(get_setting(db, "analysis.carbon_scale", settings.default_carbon_scale)),
        "veg_scale": int(get_setting(db, "analysis.veg_scale", settings.default_vegetation_scale)),
        "lc_scale": int(get_setting(db, "analysis.lc_scale", settings.default_landcover_scale)),
        "max_pixels": int(float(get_setting(db, "analysis.max_pixels", settings.max_pixels))),
        "carbon_vis_min": float(get_setting(db, "carbon.vis_min", settings.carbon_vis_min)),
        "carbon_vis_max": float(get_setting(db, "carbon.vis_max", settings.carbon_vis_max)),
        "carbon_vis_palette": palette_raw.split(",") if isinstance(palette_raw, str) else list(palette_raw),
        "carbon_legend_bins": int(get_setting(db, "carbon.legend_bins", settings.carbon_legend_bins)),
        "carbon_pool_visualization": pool_visualization,
        "carbon_pool_map_resolution_m": pool_map_resolution,
        "carbon_co2_factor": float(get_setting(db, "carbon.co2_factor", settings.carbon_co2_factor)),
    }


_TRUE_TEXT = {"true", "false", "1", "0", "yes", "no"}


def _type_error(value_type: str, value) -> str | None:
    """Why `value` cannot be stored as `value_type` (mirrors SystemConfig.typed_value)."""
    if value_type == "int":
        if isinstance(value, bool):
            return "bilangan bulat"
        if isinstance(value, int):
            return None
        try:
            int(str(value).strip())
        except (TypeError, ValueError):
            return "bilangan bulat"
        return None
    if value_type == "float":
        if isinstance(value, bool):
            return "bilangan"
        try:
            number = float(value if isinstance(value, (int, float)) else str(value).strip())
        except (TypeError, ValueError):
            return "bilangan"
        return None if math.isfinite(number) else "bilangan"
    if value_type == "bool":
        if isinstance(value, bool) or (isinstance(value, str) and value.strip().lower() in _TRUE_TEXT):
            return None
        return "true atau false"
    if value_type == "json":
        if isinstance(value, (dict, list)):
            return None
        if isinstance(value, str):
            try:
                json.loads(value)
            except ValueError:
                return "JSON yang valid"
            return None
        return "JSON yang valid"
    return None


def validate_config_value_types(updates: dict) -> dict[str, str]:
    """Reject values that `SystemConfig.typed_value` could not read back.

    A stored value of the wrong type made GET /admin/config fail with HTTP 500
    for every administrator, so it is refused before it is written.
    """
    declared = {entry[0]: entry[2] for entry in DEFAULT_CONFIGS}
    errors: dict[str, str] = {}
    for key, value in updates.items():
        value_type = declared.get(key) if isinstance(key, str) else None
        if value_type is None or value_type == "string":
            continue
        if is_secret_key(key) and (value is None or value == ""):
            continue
        expected = _type_error(value_type, value)
        if expected:
            errors[key] = f"Nilai {key} harus berupa {expected}."
    return errors


def validate_carbon_pool_visualization_updates(db: Session, updates: dict) -> dict[str, str]:
    """Validate admin-edited pool color ramps and density ranges before saving."""
    matched = {key: value for key, value in updates.items()
               if isinstance(key, str) and _CARBON_POOL_STYLE_KEY.fullmatch(key)}
    if not matched:
        return {}

    defaults = {entry[0]: entry[1] for entry in DEFAULT_CONFIGS}
    style_keys = [f"carbon.pool.{pool}.{suffix}" for pool in _CARBON_POOLS
                  for suffix in ("vis_min", "vis_max", "vis_palette")]
    stored = {row.key: row.value for row in db.query(SystemConfig).filter(SystemConfig.key.in_(style_keys)).all()}
    candidates = {}
    for pool in _CARBON_POOLS:
        prefix = f"carbon.pool.{pool}"
        for suffix in ("vis_min", "vis_max", "vis_palette"):
            key = f"{prefix}.{suffix}"
            candidates[key] = matched.get(key, stored.get(key) if stored.get(key) is not None else defaults[key])

    errors: dict[str, str] = {}
    for key, value in matched.items():
        match = _CARBON_POOL_STYLE_KEY.fullmatch(key)
        if match is None:
            continue
        field = match.group(2)
        if field in {"vis_min", "vis_max"}:
            try:
                number = float(value)
                if not math.isfinite(number) or number < 0:
                    raise ValueError
            except (TypeError, ValueError):
                errors[key] = "Rentang densitas harus berupa angka terbatas dan tidak negatif."
        else:
            colors = [part.strip().lstrip("#") for part in str(value).split(",") if part.strip()]
            if not 2 <= len(colors) <= 12 or any(not re.fullmatch(r"[0-9a-fA-F]{6}", color) for color in colors):
                errors[key] = "Palet harus berisi 2–12 warna HEX enam digit, dipisahkan koma."

    for pool in _CARBON_POOLS:
        prefix = f"carbon.pool.{pool}"
        min_key, max_key = f"{prefix}.vis_min", f"{prefix}.vis_max"
        if min_key not in matched and max_key not in matched:
            continue
        try:
            low_value, high_value = candidates[min_key], candidates[max_key]
            if low_value is None or high_value is None:
                continue
            low, high = float(low_value), float(high_value)
            if math.isfinite(low) and math.isfinite(high) and low >= high:
                for key in (min_key, max_key):
                    if key in matched and key not in errors:
                        errors[key] = "Nilai minimum harus lebih kecil daripada nilai maksimum."
        except (TypeError, ValueError):
            continue
    return errors


def validate_carbon_pool_map_resolution_updates(updates: dict) -> dict[str, str]:
    """Validate per-pool output grid choices configured by administrators."""
    errors: dict[str, str] = {}
    allowed = {str(value) for value in CARBON_POOL_MAP_RESOLUTION_OPTIONS} | {"reference"}
    for key, value in updates.items():
        if not isinstance(key, str) or not _CARBON_POOL_MAP_RESOLUTION_KEY.fullmatch(key):
            continue
        normalized = str(value).strip().lower()
        if normalized not in allowed:
            choices = ", ".join(str(value) for value in CARBON_POOL_MAP_RESOLUTION_OPTIONS)
            errors[key] = f"Pilih 'reference' atau resolusi peta yang tersedia: {choices} m."
    return errors


def reset_setting(db: Session, key: str | None = None, *, include_secrets: bool = True) -> int:
    """Reset one key (or all keys if `key` is None) back to DEFAULT_CONFIGS baseline."""
    targets = [
        c for c in DEFAULT_CONFIGS
        if (key is None or c[0] == key) and (include_secrets or not is_sensitive_config_key(c[0]))
    ]
    count = 0
    for k, value, value_type, category, label, description, is_public in targets:
        row = db.query(SystemConfig).filter_by(key=k).first()
        if row is None:
            row = SystemConfig(key=k)
            db.add(row)
        row.value = value
        row.value_type = value_type
        row.category = category
        row.label = label
        row.description = description
        row.is_public = is_public
        count += 1
    db.commit()
    invalidate()
    return count
