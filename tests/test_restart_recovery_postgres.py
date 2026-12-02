"""Restart and crash scenarios for the durable analysis queue on PostgreSQL (finding C-12).

A "restart" here is what a container restart does to the queue: the worker process
disappears mid-job (its lease is never renewed) and a new process, with a fresh database
session, takes over. Skipped unless MIGRATION_TEST_ADMIN_URL is set.
"""
from __future__ import annotations

import os
import time

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from tests.pg_support import migrated_database

pytestmark = pytest.mark.skipif(not os.environ.get("MIGRATION_TEST_ADMIN_URL"), reason="MIGRATION_TEST_ADMIN_URL not set")


@pytest.fixture(scope="module")
def maker():
    with migrated_database("sca_c12r") as url:
        engine = sa.create_engine(url)
        yield sessionmaker(bind=engine, autoflush=False)
        engine.dispose()


@pytest.fixture()
def queue(maker):
    from app.services import analysis_queue

    with maker() as db:
        db.execute(sa.text("DELETE FROM analysis_jobs"))
        db.commit()
    return analysis_queue


def _submit(maker, queue, owner="user:1", payload=None):
    with maker() as db:
        job, _created = queue.prepare(db, "carbon", payload or {"n": 1}, owner)
        queue.activate(db, job.id)
        return job.id


def _state(maker, job_id):
    with maker() as db:
        row = db.execute(sa.text("SELECT status, attempts, lease_owner FROM analysis_jobs WHERE id = :id"),
                         {"id": job_id}).one()
        return row.status, row.attempts, row.lease_owner


def test_job_survives_a_worker_crash_and_is_picked_up_again(maker, queue):
    job_id = _submit(maker, queue)
    with maker() as db:
        assert queue.claim(db, "worker-a", now=1000.0, lease=60).id == job_id
    assert _state(maker, job_id)[0] == "running"

    # worker-a dies: nothing renews the lease. A new process reaps after expiry and re-claims.
    with maker() as db:
        assert queue.reap(db, now=1030.0) == 0  # lease still valid, nothing to recover
    with maker() as db:
        assert queue.reap(db, now=1100.0) == 1
    assert _state(maker, job_id) == ("queued", 1, None)
    with maker() as db:
        assert queue.claim(db, "worker-b", now=1101.0, lease=60).id == job_id
    assert _state(maker, job_id) == ("running", 2, "worker-b")


def test_a_replaced_worker_cannot_overwrite_the_new_owners_result(maker, queue):
    job_id = _submit(maker, queue)
    with maker() as db:
        queue.claim(db, "worker-a", now=time.time() - 500, lease=60)
    with maker() as db:
        queue.reap(db)
    with maker() as db:
        queue.claim(db, "worker-b", lease=600)
    with maker() as db, pytest.raises(RuntimeError):
        queue.write_document(db, job_id, {"status": "succeeded", "result": "stale"}, token="worker-a")
    with maker() as db:
        assert queue.heartbeat(db, job_id, "worker-a") is False
        assert queue.heartbeat(db, job_id, "worker-b") is True


def test_repeated_crashes_end_in_a_clear_failure_not_an_endless_loop(maker, queue):
    job_id = _submit(maker, queue)
    clock = 2000.0
    for _ in range(3):
        with maker() as db:
            assert queue.claim(db, "doomed", now=clock, lease=10) is not None
        clock += 100
        with maker() as db:
            queue.reap(db, now=clock)
    status, attempts, owner = _state(maker, job_id)
    assert (status, attempts, owner) == ("failed", 3, None)
    with maker() as db:
        document = db.execute(sa.text("SELECT document FROM analysis_jobs WHERE id = :id"), {"id": job_id}).scalar_one()
    assert document["status_code"] == 503 and "tidak dapat dipulihkan" in document["error"]


def test_cancel_requested_before_a_crash_is_honoured_on_recovery(maker, queue):
    job_id = _submit(maker, queue)
    with maker() as db:
        queue.claim(db, "worker-a", now=3000.0, lease=10)
    with maker() as db:
        db.execute(sa.text("UPDATE analysis_jobs SET cancel_requested = true WHERE id = :id"), {"id": job_id})
        db.commit()
    with maker() as db:
        queue.reap(db, now=3100.0)
    assert _state(maker, job_id)[0] == "cancelled"
    with maker() as db:
        assert queue.claim(db, "worker-b", now=3101.0) is None


def test_request_that_never_finished_preparing_is_closed_after_restart(maker, queue):
    with maker() as db:
        job, _ = queue.prepare(db, "carbon", {"n": 2}, "user:1")
        job_id = job.id  # the API process died before activate()
    assert _state(maker, job_id)[0] == "preparing"
    with maker() as db:
        queue.reap(db, now=time.time() + 600)
    assert _state(maker, job_id)[0] == "failed"


def test_two_workers_never_claim_the_same_job(maker, queue):
    for index in range(4):
        _submit(maker, queue, owner=f"user:{index}", payload={"n": index})
    claimed = []
    sessions = [maker() for _ in range(2)]
    try:
        for turn in range(6):
            job = queue.claim(sessions[turn % 2], f"worker-{turn % 2}")
            if job is not None:
                claimed.append(job.id)
    finally:
        for session in sessions:
            session.close()
    assert len(claimed) == len(set(claimed)) == 4


def test_idempotent_resubmission_after_restart_returns_the_same_job(maker, queue):
    with maker() as db:
        first, created = queue.prepare(db, "carbon", {"n": 9}, "user:7", idempotency_key="retry-after-restart")
        first_id = first.id
    assert created is True
    with maker() as db:  # new process, same request replayed by the client
        again, created = queue.prepare(db, "carbon", {"n": 9}, "user:7", idempotency_key="retry-after-restart")
    assert created is False and again.id == first_id


# ---------------------------------------------------------------- field prediction worker


@pytest.fixture()
def field_worker(maker):
    from app.workers import field_prediction_worker as worker

    with maker() as db:
        db.execute(sa.text("DELETE FROM carbon_calibration_runs"))
        db.execute(sa.text("DELETE FROM carbon_calibration_datasets"))
        db.execute(sa.text(
            "INSERT INTO carbon_calibration_datasets (id, dataset_id, name, manifest, created_at, updated_at) "
            "VALUES (1, 'ds-restart', 'Restart', '{}'::jsonb, now(), now())"))
        db.commit()
    return worker


def _field_run(maker, worker, run_id="run-1", max_attempts=3):
    with maker() as db:
        db.execute(sa.text(
            "INSERT INTO carbon_calibration_runs (id, dataset_pk, method, target_pool, parameters, created_at, max_attempts, run_after) "
            "VALUES (:id, 1, :method, 'agb', '{}'::jsonb, now(), :max, now() - interval '1 minute')"),
            {"id": run_id, "method": worker.JOB_METHOD, "max": max_attempts})
        db.commit()
    return run_id


def _field_state(maker, run_id):
    with maker() as db:
        row = db.execute(sa.text("SELECT status, attempts, worker_id, error FROM carbon_calibration_runs WHERE id = :id"),
                         {"id": run_id}).one()
        return row.status, row.attempts, row.worker_id, row.error


def _expire(maker, run_id):
    with maker() as db:
        db.execute(sa.text("UPDATE carbon_calibration_runs SET lease_expires_at = now() - interval '1 minute' WHERE id = :id"),
                   {"id": run_id})
        db.commit()


def test_field_prediction_run_is_requeued_with_backoff_after_a_worker_crash(maker, field_worker):
    run_id = _field_run(maker, field_worker)
    assert field_worker.claim(maker, "worker-a", lease_seconds=60) == run_id
    assert _field_state(maker, run_id)[:3] == ("running", 1, "worker-a")
    assert field_worker.reconcile_expired(maker) == 0  # lease still valid
    _expire(maker, run_id)                              # worker-a dies and its lease runs out
    assert field_worker.reconcile_expired(maker) == 1
    assert _field_state(maker, run_id)[:3] == ("queued", 1, None)
    assert field_worker.claim(maker, "worker-b", lease_seconds=60) is None  # backoff: not runnable yet
    with maker() as db:
        db.execute(sa.text("UPDATE carbon_calibration_runs SET run_after = now() - interval '1 second' WHERE id = :id"), {"id": run_id})
        db.commit()
    assert field_worker.claim(maker, "worker-b", lease_seconds=60) == run_id
    assert _field_state(maker, run_id)[:3] == ("running", 2, "worker-b")


def test_a_replaced_field_prediction_worker_cannot_extend_the_lease(maker, field_worker):
    run_id = _field_run(maker, field_worker)
    field_worker.claim(maker, "worker-a", lease_seconds=60)
    _expire(maker, run_id)
    field_worker.reconcile_expired(maker)
    with maker() as db:
        db.execute(sa.text("UPDATE carbon_calibration_runs SET run_after = now() - interval '1 second'"))
        db.commit()
    field_worker.claim(maker, "worker-b", lease_seconds=60)
    assert field_worker.heartbeat(maker, run_id, "worker-a", 60) is False
    assert field_worker.heartbeat(maker, run_id, "worker-b", 60) is True


def test_field_prediction_run_fails_clearly_when_the_attempts_run_out(maker, field_worker):
    run_id = _field_run(maker, field_worker, max_attempts=2)
    for _ in range(2):
        with maker() as db:
            db.execute(sa.text("UPDATE carbon_calibration_runs SET run_after = now() - interval '1 second' WHERE status = 'queued'"))
            db.commit()
        assert field_worker.claim(maker, "doomed", lease_seconds=60) == run_id
        _expire(maker, run_id)
        field_worker.reconcile_expired(maker)
    status, attempts, worker_id, error = _field_state(maker, run_id)
    assert (status, attempts, worker_id) == ("failed", 2, None)
    assert error["code"] == "field_prediction_lease_expired"


def test_two_field_prediction_workers_never_claim_the_same_run(maker, field_worker):
    for index in range(3):
        _field_run(maker, field_worker, run_id=f"run-{index}")
    claimed = [field_worker.claim(maker, f"worker-{turn % 2}", lease_seconds=60) for turn in range(5)]
    taken = [value for value in claimed if value]
    assert len(taken) == len(set(taken)) == 3 and claimed[3:] == [None, None]
