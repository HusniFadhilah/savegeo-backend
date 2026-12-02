"""Independent review of reference (code-defined) models, tied to the exact definition reviewed (finding C-8)."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ReferenceModelReview(Base):
    __tablename__ = "reference_model_reviews"
    __table_args__ = (
        UniqueConstraint("model_key", "definition_sha256", name="uq_reference_model_review_definition"),
        CheckConstraint("decision IN ('approved', 'rejected')", name="ck_reference_model_review_decision"),
        Index("ix_reference_model_reviews_key_created", "model_key", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    model_key: Mapped[str] = mapped_column(String(120), nullable=False)
    registry_name: Mapped[str] = mapped_column(String(32), nullable=False)
    definition_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    reviewer_id: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC))
