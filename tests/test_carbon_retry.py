import pytest
import requests

from app.services import carbon_retry


@pytest.mark.parametrize("error_type", [requests.ConnectionError, requests.Timeout])
def test_transient_transport_error_recovers(monkeypatch, error_type):
    waits = []
    monkeypatch.setattr(carbon_retry.time, "sleep", waits.append)
    calls = []
    result = {"carbon_estimated": {"statistics": {"mean": 42}}}

    def compute():
        calls.append(1)
        if len(calls) < 3:
            raise error_type("remote disconnected")
        return result

    assert carbon_retry.run_carbon_with_retry(compute, job_id="same-job") is result
    assert len(calls) == 3
    assert waits == [1, 2]


def test_persistent_disconnect_remains_an_error(monkeypatch):
    monkeypatch.setattr(carbon_retry.time, "sleep", lambda _: None)
    calls = []
    error = requests.ConnectionError("offline")

    def compute():
        calls.append(1)
        raise error

    with pytest.raises(requests.ConnectionError) as caught:
        carbon_retry.run_carbon_with_retry(compute, job_id="failed-job")
    assert caught.value is error
    assert len(calls) == 3


@pytest.mark.parametrize("message", [
    "Earth Engine: 503 Service Unavailable",
    "Earth Engine returned service error: 503",
    "Upstream temporarily unavailable",
    "DEADLINE_EXCEEDED",
])
def test_transient_earth_engine_errors_recover_inside_same_job(monkeypatch, message):
    waits = []
    monkeypatch.setattr(carbon_retry.time, "sleep", waits.append)
    calls = []
    result = {"tile_url": "https://tiles.example/{z}/{x}/{y}"}

    def compute():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError(message)
        return result

    assert carbon_retry.run_carbon_with_retry(compute, job_id="same-job") is result
    assert len(calls) == 3
    assert waits == [2, 5]


def test_rate_limit_keeps_longer_backoff(monkeypatch):
    waits = []
    monkeypatch.setattr(carbon_retry.time, "sleep", waits.append)
    calls = []

    def compute():
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("429 Too Many Requests")
        return "done"

    assert carbon_retry.run_carbon_with_retry(compute, job_id="same-job") == "done"
    assert waits == [5, 15]


@pytest.mark.parametrize("error", [
    ValueError("invalid AOI"),
    ValueError("buffer radius is 500 metres"),
    requests.exceptions.SSLError("invalid certificate"),
])
def test_input_and_certificate_errors_are_not_retried(error):
    calls = []

    def compute():
        calls.append(1)
        raise error

    with pytest.raises(type(error)):
        carbon_retry.run_carbon_with_retry(compute, job_id="invalid-job")
    assert len(calls) == 1
