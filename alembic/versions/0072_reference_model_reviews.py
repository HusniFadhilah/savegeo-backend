"""Record independent reviews of reference models (finding C-8). Additive: one new table."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0072_reference_model_reviews"
down_revision: str | None = "0071_carbon_soil_samples"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "reference_model_reviews",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("model_key", sa.String(length=120), nullable=False),
        sa.Column("registry_name", sa.String(length=32), nullable=False),
        sa.Column("definition_sha256", sa.String(length=64), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("reviewer_id", sa.Integer(), sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("model_key", "definition_sha256", name="uq_reference_model_review_definition"),
        sa.CheckConstraint("decision IN ('approved', 'rejected')", name="ck_reference_model_review_decision"),
    )
    op.create_index("ix_reference_model_reviews_key_created", "reference_model_reviews", ["model_key", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_reference_model_reviews_key_created", table_name="reference_model_reviews")
    op.drop_table("reference_model_reviews")
