"""Single source of truth for the API error contract (finding C-3).

Every error response is an RFC 9457 problem document served as
``application/problem+json``. The ``code`` member is a stable, machine-readable
identifier: either the name of the HTTP status (``not_found``) or a registered
domain code (``invalid_year``). Clients map ``code`` to localized text, so a
new code must be added to :data:`DOMAIN_ERROR_CODES` and a test enforces this.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

STATUS_CODE_NAMES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    501: "not_implemented",
    502: "upstream_error",
    503: "service_unavailable",
    504: "upstream_timeout",
}

# Codes raised by domain logic. ``agent_*`` codes are allowed by prefix because
# the agent route derives them from the upstream status.
DOMAIN_ERROR_CODES: frozenset[str] = frozenset(
    {
        "approval_required",
        "approved_gee_model_unavailable",
        "calibration_failed",
        "complex_aoi",
        "crs_mismatch",
        "date_outside_coverage",
        "dem_coverage_blocked",
        "duplicate_plot_ids",
        "empty_observation_support",
        "entry_hash_mismatch",
        "evaluation_leakage",
        "evaluation_schema_mismatch",
        "expanded_size_limit",
        "extract_failed",
        "field_plots_not_imported",
        "field_prediction_failed",
        "field_prediction_lease_expired",
        "file_too_large",
        "forecast_horizon_exceeded",
        "future_date_range_end",
        "future_valid_time",
        "insufficient_independent_samples",
        "insufficient_reference_training_samples",
        "insufficient_training_groups",
        "invalid_aoi",
        "invalid_archive",
        "invalid_cloud_threshold",
        "invalid_date_range",
        "invalid_datetime",
        "invalid_resolution",
        "invalid_valid_time",
        "invalid_year",
        "large_raster_request",
        "lease_expired",
        "low_data_coverage",
        "manifest_content_mismatch",
        "manifest_hash_mismatch",
        "mfa_required",
        "mfa_step_up_required",
        "missing_component",
        "no_valid_pixels",
        "model_not_active",
        "model_not_approved",
        "model_release_invalid",
        "package_hash_mismatch",
        "package_missing_or_too_large",
        "password_reset_email_unavailable",
        "plot_area_unconfirmed",
        "plot_coordinate_review",
        "plot_count_mismatch",
        "plot_crs_mismatch",
        "promotion_guard",
        "rollback_history_missing",
        "rollback_target_missing",
        "runtime_initialization_failed",
        "saved_model_artifact_checksum_mismatch",
        "saved_model_artifact_unavailable",
        "separation_of_duties",
        "soc_sample_conflict",
        "unexpected_archive_entries",
        "unknown_job_kind",
        "unsafe_archive_paths",
        "unsupported_dataset",
        "unsupported_product",
        "unsupported_variable",
        "unsupported_version",
        "upstream_unavailable",
        "vertical_conversion_failed",
    }
)


def status_code_name(status_code: int) -> str:
    return STATUS_CODE_NAMES.get(status_code, f"http_{status_code}")


def is_registered_code(code: str) -> bool:
    return (
        code in DOMAIN_ERROR_CODES
        or code in STATUS_CODE_NAMES.values()
        or code.startswith("http_")
        or code.startswith("agent_")
    )


class ProblemDetails(BaseModel):
    """Error body returned for every 4xx and 5xx response."""

    type: str = Field(examples=["urn:savegeo:problem:404"])
    title: str
    status: int
    detail: str
    instance: str | None = None
    request_id: str | None = Field(default=None, description="Quote this value when reporting a problem.")
    error: str = Field(description="Legacy duplicate of ``detail``; kept for existing clients.")
    code: str = Field(description="Stable machine-readable error code.", examples=["not_found"])
    errors: list[dict[str, Any]] | None = Field(default=None, description="Field-level validation problems (422).")


PROBLEM_RESPONSES: dict[int | str, dict[str, Any]] = {
    status: {"model": ProblemDetails, "description": name.replace("_", " ").capitalize()}
    for status, name in STATUS_CODE_NAMES.items()
    if status in {400, 401, 403, 404, 409, 413, 422, 429, 500, 503}
}
