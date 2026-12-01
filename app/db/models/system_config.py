from __future__ import annotations

import datetime as dt
import json

from sqlalchemy import UniqueConstraint, Boolean, DateTime, ForeignKey, String, Text, event
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from app.core import config_secrets
from app.core.default_configs import is_sensitive_config_key

from app.db.base import Base


class SystemConfig(Base):
    __tablename__ = "system_config"
    __table_args__ = (UniqueConstraint("key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    # Column name stays ``value``; secret rows hold ``enc:v1:`` ciphertext (see app/core/config_secrets.py).
    value_stored: Mapped[str | None] = mapped_column("value", Text)
    value_type: Mapped[str] = mapped_column(String(16), default="string")  # string|int|float|bool|json
    category: Mapped[str] = mapped_column(String(64), default="general")
    label: Mapped[str | None] = mapped_column(String(256))
    description: Mapped[str | None] = mapped_column(Text)
    is_public: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC), onupdate=lambda: dt.datetime.now(dt.UTC)
    )
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("admin_users.id"))

    @hybrid_property
    def value(self) -> str | None:  # type: ignore[no-redef, unused-ignore]
        """Usable value: secret rows are opened transparently, legacy plaintext is returned as is."""
        if is_sensitive_config_key(self.key or ""):
            return config_secrets.unseal(self.key, self.value_stored)
        return self.value_stored

    @value.inplace.setter  # type: ignore[arg-type, unused-ignore]
    def _value_setter(self, new_value: str | None) -> None:
        self.value_stored = new_value

    @value.inplace.expression  # type: ignore[arg-type, unused-ignore]
    @classmethod
    def _value_expression(cls):
        return cls.value_stored

    def typed_value(self):
        if self.value is None:
            return None
        if self.value_type == "int":
            return int(self.value)
        if self.value_type == "float":
            return float(self.value)
        if self.value_type == "bool":
            return self.value.lower() in ("true", "1", "yes")
        if self.value_type == "json":
            return json.loads(self.value)
        return self.value

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "value": self.typed_value(),
            "raw_value": self.value,
            "value_type": self.value_type,
            "category": self.category,
            "label": self.label,
            "description": self.description,
            "is_public": self.is_public,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


def _seal_secret_rows(mapper, connection, row: SystemConfig) -> None:
    if is_sensitive_config_key(row.key or "") and row.value_stored and not config_secrets.is_sealed(row.value_stored):
        row.value_stored = config_secrets.seal(row.key, row.value_stored)


event.listen(SystemConfig, "before_insert", _seal_secret_rows)
event.listen(SystemConfig, "before_update", _seal_secret_rows)
