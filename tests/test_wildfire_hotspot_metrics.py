"""Hotspot counts are cached per event and sync timestamp (finding C-7)."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.models.wildfire_hotspot import WildfireHotspot
from app.services import wildfire_hotspot_metrics as metrics


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite_json(_type, _compiler, **_kwargs):
    return "JSON"


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    WildfireHotspot.__table__.create(engine)
    statements = {"n": 0}
    event.listen(engine, "before_cursor_execute", lambda *a, **k: statements.__setitem__("n", statements["n"] + 1))
    session = sessionmaker(bind=engine)()
    session.statements = statements
    metrics.clear()
    yield session
    session.close()
    metrics.clear()


def _add(db, event_id, n, high=0, published=True, start=0):
    now = dt.datetime(2026, 12, 5, tzinfo=dt.UTC)
    for i in range(n):
        db.add(WildfireHotspot(event_id=event_id, external_id=f"{event_id}-{start + i}", source="VIIRS", geojson={},
                               stats={"confidence_category": "High" if i < high else "nominal"},
                               is_published=published, synced_at=now))
    db.commit()


def test_counts_published_and_high_confidence_rows(db):
    _add(db, 1, 5, high=2)
    _add(db, 1, 3, published=False, start=100)
    _add(db, 2, 4, start=200)
    events = [SimpleNamespace(id=1, hotspot_last_synced_at=None), SimpleNamespace(id=2, hotspot_last_synced_at=None),
              SimpleNamespace(id=3, hotspot_last_synced_at=None)]
    assert metrics.published_counts(db, events) == {1: (5, 2), 2: (4, 0), 3: (0, 0)}


def test_second_call_for_the_same_sync_runs_no_query(db):
    _add(db, 1, 5, high=1)
    synced = dt.datetime(2026, 12, 5, 1, tzinfo=dt.UTC)
    events = [SimpleNamespace(id=1, hotspot_last_synced_at=synced)]
    assert metrics.published_counts(db, events) == {1: (5, 1)}
    before = db.statements["n"]
    assert metrics.published_counts(db, events) == {1: (5, 1)}
    assert db.statements["n"] == before


def test_a_new_sync_timestamp_is_recounted(db):
    _add(db, 1, 5)
    first = dt.datetime(2026, 12, 5, 1, tzinfo=dt.UTC)
    assert metrics.published_counts(db, [SimpleNamespace(id=1, hotspot_last_synced_at=first)]) == {1: (5, 0)}
    _add(db, 1, 3, high=3, start=50)  # a sync adds rows and moves the timestamp
    second = first + dt.timedelta(hours=3)
    assert metrics.published_counts(db, [SimpleNamespace(id=1, hotspot_last_synced_at=second)]) == {1: (8, 3)}


def test_expired_entries_are_recounted(db, monkeypatch):
    _add(db, 1, 2)
    events = [SimpleNamespace(id=1, hotspot_last_synced_at=None)]
    metrics.published_counts(db, events)
    _add(db, 1, 1, start=9)
    monkeypatch.setattr(metrics, "TTL_SECONDS", -1.0)
    assert metrics.published_counts(db, events) == {1: (3, 0)}
