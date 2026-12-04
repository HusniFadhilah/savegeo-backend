"""Record the administrator who imports a legacy model into the registry."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0073_uploaded_model_import_custody"
down_revision: str | None = "0072_reference_model_reviews"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "uploaded_models",
        sa.Column("imported_by", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_uploaded_models_imported_by_admin_users",
        "uploaded_models",
        "admin_users",
        ["imported_by"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_uploaded_models_imported_by_admin_users",
        "uploaded_models",
        type_="foreignkey",
    )
    op.drop_column("uploaded_models", "imported_by")
