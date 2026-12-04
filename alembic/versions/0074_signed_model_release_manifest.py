"""Persist independently verified model release manifests."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0074_signed_model_manifest"
down_revision: str | None = "0073_model_import_custody"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("uploaded_models", sa.Column("release_manifest_sha256", sa.String(length=64), nullable=True))
    op.add_column("uploaded_models", sa.Column("release_signing_key_id", sa.String(length=128), nullable=True))
    op.add_column(
        "uploaded_models",
        sa.Column("release_signature_verified", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "uploaded_models",
        sa.Column("release_manifest", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("uploaded_models", "release_manifest")
    op.drop_column("uploaded_models", "release_signature_verified")
    op.drop_column("uploaded_models", "release_signing_key_id")
    op.drop_column("uploaded_models", "release_manifest_sha256")
