"""Provider keys in system_config are sealed at rest (finding R-9)."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import config_secrets, secret_encryption
from app.db.models.system_config import SystemConfig
from app.services import config_service

SECRET_KEY_NAME = "ai.openai_api_key"
POOL_KEY_NAME = "ai.backup_keys.gemini"


@pytest.fixture
def keyring(monkeypatch):
    config = SimpleNamespace(
        secret_encryption_keys=SecretStr(json.dumps({"v1": base64.b64encode(b"k" * 32).decode()})),
        secret_encryption_active_key_id="v1", app_env="development",
    )
    monkeypatch.setattr(secret_encryption, "get_settings", lambda: config)
    monkeypatch.setattr(config_secrets, "get_settings", lambda: config)
    return config


@pytest.fixture
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SystemConfig.__table__.create(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    config_service.invalidate()
    with factory() as db:
        yield db
    config_service.invalidate()
    engine.dispose()


def _raw(db, key):
    return db.execute(text("SELECT value FROM system_config WHERE key = :k"), {"k": key}).scalar_one()


def test_secret_rows_are_stored_sealed_and_read_back_transparently(keyring, session):
    session.add(SystemConfig(key=SECRET_KEY_NAME, value="sk-fixture-value", value_type="string"))
    session.add(SystemConfig(key=POOL_KEY_NAME, value="k1,k2", value_type="string"))
    session.add(SystemConfig(key="ai.model", value="plain-model", value_type="string"))
    session.commit()
    for key in (SECRET_KEY_NAME, POOL_KEY_NAME):
        stored = _raw(session, key)
        assert stored.startswith(config_secrets.PREFIX)
        envelope = base64.urlsafe_b64decode(stored[len(config_secrets.PREFIX):])
        assert b"sk-fixture-value" not in envelope and b"k1,k2" not in envelope  # a base64 text check would be flaky
    assert _raw(session, "ai.model") == "plain-model"
    session.expire_all()
    assert session.query(SystemConfig).filter_by(key=SECRET_KEY_NAME).one().value == "sk-fixture-value"
    assert config_service.get_setting(session, POOL_KEY_NAME) == "k1,k2"


def test_updates_are_sealed_and_ciphertext_is_bound_to_the_key_name(keyring, session):
    row = SystemConfig(key=SECRET_KEY_NAME, value="first", value_type="string")
    session.add(row)
    session.commit()
    row.value = "second"
    session.commit()
    stored = _raw(session, SECRET_KEY_NAME)
    assert stored.startswith(config_secrets.PREFIX)
    session.expire_all()
    assert session.query(SystemConfig).one().value == "second"
    # The same envelope moved to another key must not open.
    assert config_secrets.unseal("ai.anthropic_api_key", stored) == ""


def test_legacy_plaintext_rows_stay_readable_until_migrated(keyring, session):
    session.execute(text("INSERT INTO system_config (key, value, value_type, category, is_public, updated_at) "
                         "VALUES (:k, 'legacy-plain', 'string', 'ai', 0, '2026-01-01 00:00:00')"), {"k": SECRET_KEY_NAME})
    session.commit()
    assert session.query(SystemConfig).one().value == "legacy-plain"


def test_unreadable_envelope_reads_as_unset_and_does_not_break_the_cache(keyring, session, monkeypatch):
    session.add(SystemConfig(key=SECRET_KEY_NAME, value="sk-fixture-value", value_type="string"))
    session.add(SystemConfig(key="ai.model", value="m", value_type="string"))
    session.commit()
    other = SimpleNamespace(
        secret_encryption_keys=SecretStr(json.dumps({"v9": base64.b64encode(b"z" * 32).decode()})),
        secret_encryption_active_key_id="v9", app_env="development",
    )
    monkeypatch.setattr(secret_encryption, "get_settings", lambda: other)
    session.expire_all()
    config_service.invalidate()
    assert config_service.get_setting(session, SECRET_KEY_NAME) == ""
    assert config_service.get_setting(session, "ai.model") == "m"


def test_production_refuses_to_store_a_secret_without_a_keyring(monkeypatch):
    empty = SimpleNamespace(secret_encryption_keys=SecretStr(""), secret_encryption_active_key_id="", app_env="production")
    monkeypatch.setattr(secret_encryption, "get_settings", lambda: empty)
    monkeypatch.setattr(config_secrets, "get_settings", lambda: empty)
    with pytest.raises(secret_encryption.SecretEncryptionError):
        config_secrets.seal(SECRET_KEY_NAME, "sk-fixture-value")
    empty.app_env = "development"
    assert config_secrets.seal(SECRET_KEY_NAME, "sk-fixture-value") == "sk-fixture-value"


def test_masked_admin_view_never_exposes_the_value(keyring, session):
    row = SystemConfig(key=SECRET_KEY_NAME, value="sk-fixture-value", value_type="string")
    session.add(row)
    session.commit()
    view = config_service.mask_config_dict(row)
    assert "sk-fixture-value" not in json.dumps(view) and view["is_configured"] is True


def test_migration_script_seals_plaintext_once_and_is_idempotent(keyring, session):
    from scripts import encrypt_config_secrets as script

    for key, value in ((SECRET_KEY_NAME, "legacy-a"), (POOL_KEY_NAME, "legacy-b"), ("ai.model", "plain")):
        session.execute(text("INSERT INTO system_config (key, value, value_type, category, is_public, updated_at) "
                             "VALUES (:k, :v, 'string', 'ai', 0, '2026-01-01 00:00:00')"), {"k": key, "v": value})
    session.commit()

    dry = script.run(session, apply=False)
    assert dry["plaintext"] == 2 and dry["converted"] == 0
    assert _raw(session, SECRET_KEY_NAME) == "legacy-a"

    done = script.run(session, apply=True)
    session.commit()
    assert done["converted"] == 2 and sorted(done["keys_converted"]) == [POOL_KEY_NAME, SECRET_KEY_NAME]
    assert _raw(session, SECRET_KEY_NAME).startswith(config_secrets.PREFIX)
    assert _raw(session, "ai.model") == "plain"
    session.expire_all()
    assert {r.key: r.value for r in session.query(SystemConfig)}[SECRET_KEY_NAME] == "legacy-a"

    again = script.run(session, apply=True)
    assert again["converted"] == 0 and again["sealed_already"] == 2
