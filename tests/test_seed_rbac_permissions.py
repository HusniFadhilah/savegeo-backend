"""The RBAC seed runs after migrations on every deploy and rewrites role grants."""
from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models.role import Permission, Role, role_permissions
from scripts import seed_rbac

APP_DIR = Path(__file__).resolve().parents[1] / "app"


def test_every_permission_an_endpoint_requires_is_seeded():
    """A code missing here is stripped from the admin role by the next seed run."""
    required = {
        code
        for path in APP_DIR.rglob("*.py")
        for code in re.findall(r"""require_permission\(\s*["']([^"']+)["']""", path.read_text(encoding="utf-8"))
    }
    assert required, "the scan found no require_permission() call"
    assert required - {code for code, _ in seed_rbac.PERMISSIONS} == set()


def test_reseed_keeps_the_model_approval_grant_from_migration_0058(monkeypatch):
    engine = create_engine("sqlite://")
    Role.__table__.create(engine)
    Permission.__table__.create(engine)
    role_permissions.create(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(seed_rbac, "SessionLocal", sessions)

    try:
        # The state a migrated database is in before the seed runs.
        with sessions() as db:
            approve = Permission(code="model.approve", description="from migration 0058")
            db.add(Role(name="admin", description="admin", is_default=True, permissions=[approve]))
            db.commit()

        seed_rbac.seed_rbac()

        with sessions() as db:
            granted = {
                role.name: {permission.code for permission in role.permissions}
                for role in db.query(Role).all()
            }
        assert "model.approve" in granted["admin"]
        assert "model.approve" not in granted["viewer"]
        assert "model.approve" not in granted["geospatial_expert"]
    finally:
        engine.dispose()
