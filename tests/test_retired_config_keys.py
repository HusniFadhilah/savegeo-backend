"""OBS-02: System Config must not show entries that the server never reads.

CORS origins, the region API base URL and the ESRI collection id are read from
environment settings (`app.core.config.Settings`), so editable rows for them in
System Config would mislead administrators into thinking a change takes effect.
"""
from types import SimpleNamespace

from app.core.default_configs import DEFAULT_CONFIGS, RETIRED_CONFIG_KEYS
from app.services import config_service

ENV_ONLY_KEYS = {"app.allowed_origins", "app.region_api_base", "app.esri_collection_id"}


def test_env_only_settings_are_not_in_the_admin_catalog():
    catalog = {entry[0] for entry in DEFAULT_CONFIGS}
    assert not ENV_ONLY_KEYS & catalog
    assert ENV_ONLY_KEYS <= RETIRED_CONFIG_KEYS


def test_retired_rows_left_in_database_are_hidden_from_listing(monkeypatch):
    rows = [SimpleNamespace(key="app.name"), SimpleNamespace(key="app.allowed_origins")]

    class FakeQuery:
        def __init__(self):
            self.rows = rows

        def filter(self, *_args):
            return self

        def all(self):
            return list(self.rows)

    class FakeDb:
        def query(self, *_args):
            return FakeQuery()

    monkeypatch.setattr(config_service, "ensure_default_settings", lambda _db: 0)
    keys = [row.key for row in config_service.get_all_settings(FakeDb())]
    assert keys == ["app.name"]
