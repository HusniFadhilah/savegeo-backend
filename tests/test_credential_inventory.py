"""Credential inventory reports state, age, and next action without ever printing a value (R-9)."""
from __future__ import annotations

import base64
import datetime as dt
import json
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import config_secrets, secret_encryption
from app.db.models.gee_credential import GEECredential
from app.db.models.system_config import SystemConfig
from scripts import credential_inventory as inventory

NOW = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)


@pytest.fixture
def keyring(monkeypatch):
    config = SimpleNamespace(
        secret_encryption_keys=SecretStr(json.dumps({"v1": base64.b64encode(b"k" * 32).decode()})),
        secret_encryption_active_key_id="v1", app_env="development",
    )
    monkeypatch.setattr(secret_encryption, "get_settings", lambda: config)
    monkeypatch.setattr(config_secrets, "get_settings", lambda: config)


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SystemConfig.__table__.create(engine)
    GEECredential.__table__.create(engine)
    with sessionmaker(bind=engine, autoflush=False)() as db:
        yield db
    engine.dispose()


def test_inventory_reports_state_age_and_action_without_values(keyring, session):
    session.execute(text(
        "INSERT INTO system_config (key, value, value_type, category, is_public, updated_at) VALUES "
        "('ai.openai_api_key', 'legacy-secret-value', 'string', 'ai', 0, '2026-01-01 00:00:00')"
    ))
    session.add(SystemConfig(key="ai.gemini_api_key", value="fresh-secret-value", value_type="string",
                             updated_at=NOW - dt.timedelta(days=3)))
    session.add(SystemConfig(key="ai.model", value="plain", value_type="string"))
    session.add(SystemConfig(key="ai.deepseek_api_key", value="", value_type="string"))
    session.commit()
    environ = {"SOME_API_KEY": "x", "DATABASE_URL": "postgresql://u:pw@h/db", "PLAIN": "y", "EMPTY_TOKEN": ""}

    report = inventory.build(session, now=NOW, environ=environ, read_object=lambda path: b"")

    by_name = {item["name"]: item for item in report["items"]}
    assert by_name["ai.openai_api_key"]["state"] == "plaintext"
    assert by_name["ai.openai_api_key"]["action"] == "migrate_required"
    assert by_name["ai.gemini_api_key"]["state"] == "sealed" and by_name["ai.gemini_api_key"]["action"] == "ok"
    assert "ai.model" not in by_name and "ai.deepseek_api_key" not in by_name
    assert by_name["DATABASE_URL"]["embedded_credential_in_url"] is True
    assert "PLAIN" not in by_name and "EMPTY_TOKEN" not in by_name
    dumped = json.dumps(report) + inventory.render_table(report)
    for secret in ("legacy-secret-value", "fresh-secret-value", "pw@h"):
        assert secret not in dumped


def test_old_sealed_credentials_are_flagged_for_provider_rotation(keyring, session):
    session.add(SystemConfig(key="ai.gemini_api_key", value="v", value_type="string",
                             updated_at=dt.datetime(2025, 1, 1, tzinfo=dt.UTC)))
    session.commit()
    report = inventory.build(session, now=NOW, environ={}, read_object=lambda path: b"")
    assert report["items"][0]["action"] == "provider_rotation_required"
    assert report["summary"] == {"provider_rotation_required": 1}
