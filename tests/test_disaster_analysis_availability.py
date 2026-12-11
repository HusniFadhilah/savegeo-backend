"""OBS-11: the event list and the event detail must agree on which analyses are available."""
from types import SimpleNamespace

import pytest

from app.api.routes import disaster_events
from app.services.disaster_capability_service import CapabilityCheck

MODEL = {
    "model_id": "flood_model",
    "user_label": "Flood extent",
    "category": "flood",
    "output_type": "raster",
    "limitations": [],
}
EVENT = SimpleNamespace(id=7, disaster_type="flood")


def _pair(run_id: int, valid: bool):
    run = SimpleNamespace(id=run_id, model_id="flood_model", status="completed", to_dict=lambda: {"id": run_id})
    statistics = {"area_ha": 1} if valid else {}
    result = SimpleNamespace(id=run_id * 10, statistics=statistics, is_published=True,
                             to_dict=lambda include_features=True: {"statistics": statistics, "comparison": {"pre": 1, "post": 2}})
    return run, result


@pytest.fixture()
def registry(monkeypatch):
    serialized = []
    monkeypatch.setattr(disaster_events.disaster_repo, "get_event", lambda db, event_id: EVENT)
    monkeypatch.setattr(disaster_events.disaster_model_registry, "list_models", lambda **kw: [dict(MODEL)])
    monkeypatch.setattr(
        disaster_events.disaster_capability_service, "validate_persisted_result",
        lambda db, event, run, result, **kw: CapabilityCheck(bool(result.statistics), "available" if result.statistics else "stale",
                                                            () if result.statistics else ("stale",)),
    )

    def serialize(db, run, result, **kw):
        serialized.append(run.id)
        return {"run": run.id}

    monkeypatch.setattr(disaster_events, "serialize_result_for_view", serialize)
    return serialized


def test_detail_uses_the_newest_valid_published_run(monkeypatch, registry):
    newer_invalid, older_valid = _pair(2, valid=False), _pair(1, valid=True)
    monkeypatch.setattr(disaster_events.disaster_repo, "list_published_analyses", lambda db, event_id: [newer_invalid, older_valid])
    entries = disaster_events._build_analyses(None, EVENT.id)
    assert [entry["available"] for entry in entries] == [True]
    assert entries[0]["run"] == {"id": 1}


def test_detail_reports_unavailable_when_no_published_run_is_valid(monkeypatch, registry):
    monkeypatch.setattr(disaster_events.disaster_repo, "list_published_analyses", lambda db, event_id: [_pair(2, valid=False)])
    entries = disaster_events._build_analyses(None, EVENT.id)
    assert [entry["available"] for entry in entries] == [False]
    assert entries[0]["availability_reason"] == ["stale"]


def test_published_runs_are_read_once_per_event(monkeypatch, registry):
    calls = []
    monkeypatch.setattr(disaster_events.disaster_model_registry, "list_models", lambda **kw: [dict(MODEL), {**MODEL, "model_id": "other"}])
    monkeypatch.setattr(disaster_events.disaster_repo, "list_published_analyses",
                        lambda db, event_id: calls.append(event_id) or [_pair(1, valid=True)])
    disaster_events._build_analyses(None, EVENT.id)
    assert calls == [EVENT.id]


def test_statistics_completeness_does_not_serialize_results(monkeypatch, registry):
    """Serializing can refresh Earth Engine tile URLs; completeness needs only availability."""
    monkeypatch.setattr(disaster_events.disaster_repo, "list_published_analyses", lambda db, event_id: [_pair(1, valid=True)])
    monkeypatch.setattr(disaster_events, "_get_published_event", lambda db, event_id: SimpleNamespace(
        id=EVENT.id, name="Banjir", disaster_type="flood", event_date=None, start_date=None, end_date=None))
    monkeypatch.setattr(disaster_events, "_compatible_model_ids", lambda event: {"flood_model"})
    monkeypatch.setattr(disaster_events, "get_available_cross_layer_stats", lambda db, event_id: [])
    seen = {}
    monkeypatch.setattr(disaster_events, "build_completeness", lambda disaster_type, analyses: seen.setdefault("a", analyses) and {})
    body = disaster_events.get_disaster_statistics(EVENT.id, viewer=None, db=None)
    assert registry == []
    assert [entry["available"] for entry in seen["a"]] == [True]
    assert seen["a"][0]["result"]["comparison"] == {"pre": 1, "post": 2}
    assert "flood_model" in body["kpis"]
