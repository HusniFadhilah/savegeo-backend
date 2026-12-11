import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

from app import main
from app.services import arcgis_service


def test_arcgis_failure_rolls_back_before_earth_engine_initialization(monkeypatch):
    db = Mock()
    app = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setattr(main, 'SessionLocal', lambda: db)
    monkeypatch.setattr(main, 'configure_arcgis_from_db', Mock(side_effect=RuntimeError('failed transaction')))

    def initialize(session):
        assert session is db
        db.rollback.assert_called_once_with()
        return True

    monkeypatch.setattr(main.gee_service, 'initialize_ee', initialize)

    async def run():
        async with main.lifespan(app):
            assert app.state.ee_initialized is True

    asyncio.run(run())
    db.close.assert_called_once_with()


def test_arcgis_initialization_reads_config_without_seeding(monkeypatch):
    settings = SimpleNamespace(arcgis_enabled=False, arcgis_portal_url='https://example.test',
                               arcgis_auth_mode='none', arcgis_api_key='', arcgis_request_timeout=30)
    client = Mock()
    monkeypatch.setattr(arcgis_service, 'get_settings', lambda: settings)
    monkeypatch.setattr(arcgis_service.config_service, 'get_setting', lambda db, key, default: default)
    seed = Mock(side_effect=AssertionError('startup must not seed default rows'))
    monkeypatch.setattr(arcgis_service.config_service, 'get_all_settings', seed)

    arcgis_service._configure_arcgis_from_db(object(), client)
    client.configure.assert_called_once()
    seed.assert_not_called()


def test_earth_engine_retry_is_bounded_and_can_recover(monkeypatch):
    from app.services import gee_runtime

    db = Mock()
    app = SimpleNamespace(state=SimpleNamespace(ee_initialized=False))
    clock = [100.0]
    initializer = Mock(side_effect=[False, True])
    monkeypatch.setattr(gee_runtime, '_last_attempt', 0.0)
    monkeypatch.setattr(gee_runtime.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(gee_runtime, 'SessionLocal', lambda: db)
    monkeypatch.setattr(gee_runtime.gee_service, 'initialize_ee', initializer)

    assert gee_runtime.ensure_initialized(app) is False
    assert gee_runtime.ensure_initialized(app) is False
    assert initializer.call_count == 1
    clock[0] += gee_runtime._RETRY_INTERVAL_SECONDS + 1
    assert gee_runtime.ensure_initialized(app) is True
    assert gee_runtime.ensure_initialized(app) is True
    assert initializer.call_count == 2
    assert db.close.call_count == 2


def test_earth_engine_retry_failure_keeps_gate_closed(monkeypatch):
    from app.services import gee_runtime

    db = Mock()
    app = SimpleNamespace(state=SimpleNamespace(ee_initialized=False))
    monkeypatch.setattr(gee_runtime, '_last_attempt', 0.0)
    monkeypatch.setattr(gee_runtime, 'SessionLocal', lambda: db)
    monkeypatch.setattr(gee_runtime.gee_service, 'initialize_ee', Mock(side_effect=RuntimeError('unavailable')))
    assert gee_runtime.ensure_initialized(app) is False
    assert app.state.ee_initialized is False
    db.close.assert_called_once_with()
