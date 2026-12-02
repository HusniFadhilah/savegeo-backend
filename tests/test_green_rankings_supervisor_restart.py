"""Restart behaviour of the green-ranking supervisor: abandoned leases are released, nothing else is touched (finding C-12)."""
from __future__ import annotations

import json
import sqlite3

import pytest

from app.workers import green_rankings_supervisor as supervisor

OWNER = "admin:green-ranking-refresh-20261201-city-2024"


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "ROOT", tmp_path)
    return tmp_path


def _database(root, runs):
    with sqlite3.connect(root / "rankings.sqlite3") as connection:
        connection.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, owner TEXT, done INTEGER, lease INTEGER)")
        connection.executemany("INSERT INTO runs VALUES (?, ?, ?, ?)", runs)


def _checkpoint(root, name, **state):
    (root / f"green-ranking-{name}.json").write_text(json.dumps(state), encoding="utf-8")


def _lease(root, run_id):
    with sqlite3.connect(root / "rankings.sqlite3") as connection:
        return connection.execute("SELECT lease FROM runs WHERE id = ?", (run_id,)).fetchone()[0]


def test_first_start_with_no_database_does_nothing(root):
    assert supervisor._reset_checkpoint_leases() == 0


def test_abandoned_lease_of_a_running_checkpoint_is_released(root):
    _database(root, [("r1", OWNER, 0, 1234)])
    _checkpoint(root, "city-2024", status="running", level="city", year=2024, run_id="r1")
    assert supervisor._reset_checkpoint_leases() == 1
    assert _lease(root, "r1") == 0


def test_finished_foreign_and_malformed_runs_are_left_alone(root):
    _database(root, [("done", OWNER, 1, 99), ("foreign", "admin:someone-else", 0, 77), ("other-level", OWNER, 0, 55)])
    _checkpoint(root, "a", status="completed", level="city", year=2024, run_id="done")
    _checkpoint(root, "b", status="running", level="city", year=2024, run_id="done")          # run already done
    _checkpoint(root, "c", status="running", level="city", year=2024, run_id="foreign")       # owner mismatch
    _checkpoint(root, "d", status="running", level="province", year=2024, run_id="other-level")  # unknown level
    (root / "green-ranking-broken.json").write_text("{not json", encoding="utf-8")
    assert supervisor._reset_checkpoint_leases() == 0
    assert [_lease(root, run) for run in ("done", "foreign", "other-level")] == [99, 77, 55]


def test_recovery_is_idempotent_across_repeated_restarts(root):
    _database(root, [("r1", OWNER, 0, 1234)])
    _checkpoint(root, "city-2024", status="running", level="city", year=2024, run_id="r1")
    assert [supervisor._reset_checkpoint_leases() for _ in range(3)] == [1, 0, 0]


def test_api_readiness_is_false_when_the_api_is_down(monkeypatch):
    monkeypatch.setattr(supervisor, "API_READY_URL", "http://127.0.0.1:9/api/ready")
    assert supervisor._api_is_ready() is False
