"""Reconcile database column definitions with the SQLAlchemy models (finding C-6).

Two safe, data-preserving corrections:

* JSON columns that the models declare as JSONB are converted with an explicit
  ``USING column::jsonb`` cast. No value is dropped; only the storage type changes.
* Timestamp columns that the models require are set to NOT NULL. Any pre-existing
  NULL is first filled from a sibling timestamp (``updated_at`` or ``created_at``)
  and otherwise with the Unix epoch, a visibly artificial sentinel that is never
  mistaken for a real event time. Counts of filled rows are logged. A
  ``now()`` server default is added so non-ORM inserts cannot violate the new rule.

Both steps are idempotent: a column already in the target state is skipped.
"""

from collections.abc import Sequence
import logging

import sqlalchemy as sa
from alembic import op

revision: str = "0070_reconcile_schema_models"
down_revision: str | None = "0069_blue_carbon_open_catalog_db"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

JSON_TO_JSONB = (
    ("analysis_provenance", "parameters"),
    ("analysis_provenance", "cloud_mask"),
    ("analysis_provenance", "provenance"),
    ("analysis_provenance", "quality_flags"),
    ("analysis_provenance", "confidence"),
    ("analysis_provenance", "artifact_checksums"),
    ("carbon_calibration_datasets", "manifest"),
    ("carbon_calibration_datasets", "validation_report"),
    ("carbon_calibration_datasets", "provenance"),
    ("carbon_calibration_files", "metadata_json"),
    ("carbon_calibration_models", "metadata_json"),
    ("carbon_calibration_runs", "parameters"),
    ("carbon_calibration_runs", "metrics"),
    ("carbon_calibration_runs", "error"),
    ("carbon_field_plots", "geometry_original"),
    ("carbon_field_plots", "geometry_normalized"),
    ("carbon_field_plots", "attributes"),
    ("carbon_field_plots", "uncertainty"),
)

REQUIRE_TIMESTAMP = (
    ("carbon_field_observations", "created_at"),
    ("dmrv_audit_events", "created_at"),
    ("dmrv_boundary_versions", "created_at"),
    ("dmrv_evidence_packages", "created_at"),
    ("dmrv_idempotency_keys", "created_at"),
    ("dmrv_import_batches", "created_at"),
    ("dmrv_integrity_documents", "created_at"),
    ("dmrv_integrity_records", "created_at"),
    ("dmrv_integrity_records", "updated_at"),
    ("dmrv_integrity_revisions", "created_at"),
    ("dmrv_jobs", "created_at"),
    ("dmrv_monitoring_periods", "created_at"),
    ("dmrv_monitoring_periods", "updated_at"),
    ("dmrv_project_members", "created_at"),
    ("dmrv_projects", "created_at"),
    ("dmrv_projects", "updated_at"),
    ("dmrv_review_findings", "created_at"),
    ("dmrv_review_findings", "updated_at"),
    ("dmrv_snapshots", "created_at"),
    ("dmrv_submissions", "created_at"),
    ("dmrv_survey_plots", "created_at"),
    ("dmrv_survey_visits", "created_at"),
)


def _column(connection, table: str, column: str):
    return connection.execute(
        sa.text(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": column},
    ).first()


def _has_column(connection, table: str, column: str) -> bool:
    return _column(connection, table, column) is not None


def upgrade() -> None:
    connection = op.get_bind()
    for table, column in JSON_TO_JSONB:
        row = _column(connection, table, column)
        if row is None or row.data_type != "json":
            continue
        op.execute(sa.text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" TYPE JSONB USING "{column}"::jsonb'))

    for table, column in REQUIRE_TIMESTAMP:
        row = _column(connection, table, column)
        if row is None:
            continue
        if row.is_nullable == "YES":
            siblings = [c for c in ("updated_at", "created_at") if c != column and _has_column(connection, table, c)]
            fill = ", ".join([f'"{c}"' for c in siblings] + ["TIMESTAMPTZ 'epoch'"])
            result = connection.execute(
                sa.text(f'UPDATE "{table}" SET "{column}" = COALESCE({fill}) WHERE "{column}" IS NULL')
            )
            if result.rowcount:
                log.warning("0070: filled %s NULL values in %s.%s", result.rowcount, table, column)
            op.execute(sa.text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" SET NOT NULL'))
        op.execute(sa.text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" SET DEFAULT now()'))


def downgrade() -> None:
    connection = op.get_bind()
    for table, column in REQUIRE_TIMESTAMP:
        if _column(connection, table, column) is None:
            continue
        op.execute(sa.text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" DROP DEFAULT'))
        op.execute(sa.text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" DROP NOT NULL'))
    for table, column in JSON_TO_JSONB:
        row = _column(connection, table, column)
        if row is None or row.data_type != "jsonb":
            continue
        op.execute(sa.text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" TYPE JSON USING "{column}"::json'))
