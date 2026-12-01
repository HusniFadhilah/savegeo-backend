"""Store reviewed soil organic carbon interval observations."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0071_carbon_soil_samples"
down_revision: str | None = "0070_reconcile_schema_models"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "carbon_soil_samples",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("dataset_pk", sa.Integer(), nullable=False),
        sa.Column("identity_key", sa.String(length=64), nullable=False),
        sa.Column("site_id", sa.String(length=128), nullable=False),
        sa.Column("sample_code", sa.String(length=128), nullable=False),
        sa.Column("depth_start_cm", sa.Float(), nullable=False),
        sa.Column("depth_end_cm", sa.Float(), nullable=False),
        sa.Column("thickness_cm", sa.Float(), nullable=False),
        sa.Column("bulk_density_g_cm3", sa.Float(), nullable=False),
        sa.Column("organic_carbon_pct", sa.Float(), nullable=False),
        sa.Column("ct_g_cm2_reported", sa.Float(), nullable=True),
        sa.Column("ct_g_cm2_calculated", sa.Float(), nullable=False),
        sa.Column("soc_stock_tC_ha_reported", sa.Float(), nullable=True),
        sa.Column("soc_stock_tC_ha_calculated", sa.Float(), nullable=False),
        sa.Column("transect_area_m2", sa.Float(), nullable=True),
        sa.Column("transect_area_ha", sa.Float(), nullable=True),
        sa.Column("source_file_id", sa.Integer(), nullable=True),
        sa.Column("source_file_name", sa.String(length=255), nullable=False),
        sa.Column("source_file_sha256", sa.String(length=64), nullable=False),
        sa.Column("source_row_number", sa.Integer(), nullable=False),
        sa.Column("raw", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("qa_status", sa.String(length=32), nullable=False, server_default="review"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["dataset_pk"], ["carbon_calibration_datasets.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_file_id"], ["carbon_calibration_files.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dataset_pk", "identity_key", name="uq_carbon_soil_sample_identity"),
    )
    op.create_index("ix_carbon_soil_samples_dataset_pk", "carbon_soil_samples", ["dataset_pk"])
    op.create_index("ix_carbon_soil_samples_source_file_id", "carbon_soil_samples", ["source_file_id"])
    op.create_index("ix_carbon_soil_samples_source_file_sha256", "carbon_soil_samples", ["source_file_sha256"])
    op.create_index(
        "ix_carbon_soil_sample_lookup",
        "carbon_soil_samples",
        ["dataset_pk", "site_id", "sample_code"],
    )


def downgrade() -> None:
    op.drop_index("ix_carbon_soil_sample_lookup", table_name="carbon_soil_samples")
    op.drop_index("ix_carbon_soil_samples_source_file_sha256", table_name="carbon_soil_samples")
    op.drop_index("ix_carbon_soil_samples_source_file_id", table_name="carbon_soil_samples")
    op.drop_index("ix_carbon_soil_samples_dataset_pk", table_name="carbon_soil_samples")
    op.drop_table("carbon_soil_samples")
