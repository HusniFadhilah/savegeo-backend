"""SamGeo inference is handed to an isolated runner container; requests are validated."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from app.services import samgeo_isolation as iso
from app.workers import samgeo_runner

ROOT = Path(__file__).resolve().parents[1]


def _job(tmp_path: Path, **request) -> Path:
    folder = tmp_path / str(uuid4())
    folder.mkdir()
    (folder / "input.tif").write_bytes(b"II*\x00")
    (folder / iso.REQUEST_NAME).write_text(json.dumps(request), encoding="utf-8")
    return folder


def test_heartbeat_freshness(tmp_path):
    assert not iso.runner_alive(tmp_path)
    iso.touch_heartbeat(tmp_path)
    assert iso.runner_alive(tmp_path)
    assert not iso.runner_alive(tmp_path, now=time.time() + iso.HEARTBEAT_MAX_AGE_SECONDS + 5)


@pytest.mark.parametrize("request_body", [
    {"mode": "shell", "prompt": "", "confidence": 0.5},
    {"mode": "automatic", "prompt": "x" * 501, "confidence": 0.5},
    {"mode": "automatic", "prompt": "", "confidence": 1.5},
    {"mode": "automatic", "prompt": "", "confidence": float("nan")},
    {"mode": "automatic", "prompt": "", "confidence": True},
    {"mode": "automatic", "prompt": 7, "confidence": 0.5},
    {"mode": "prompt_based", "prompt": "  ", "confidence": 0.5},
    ["automatic"],
])
def test_runner_rejects_out_of_bounds_requests(tmp_path, request_body):
    folder = _job(tmp_path, **(request_body if isinstance(request_body, dict) else {}))
    assert iso.validated_request(tmp_path, folder, request_body) is None


def test_runner_accepts_valid_request_and_rejects_foreign_folders(tmp_path):
    folder = _job(tmp_path, mode="automatic", prompt="", confidence=0.5)
    ok = {"mode": "automatic", "prompt": "", "confidence": 0.5}
    assert iso.validated_request(tmp_path, folder, ok) == ok
    outside = tmp_path / "bukan-uuid"
    outside.mkdir()
    (outside / "input.tif").write_bytes(b"x")
    assert iso.validated_request(tmp_path, outside, ok) is None
    nested = folder / str(uuid4())
    nested.mkdir()
    (nested / "input.tif").write_bytes(b"x")
    assert iso.validated_request(tmp_path, nested, ok) is None


def test_runner_requires_regular_input_file(tmp_path):
    folder = _job(tmp_path, mode="automatic", prompt="", confidence=0.5)
    (folder / "input.tif").unlink()
    ok = {"mode": "automatic", "prompt": "", "confidence": 0.5}
    assert iso.validated_request(tmp_path, folder, ok) is None


def test_invalid_request_is_answered_without_running_model(tmp_path, monkeypatch):
    folder = _job(tmp_path, mode="shell", prompt="", confidence=0.5)
    called = []
    monkeypatch.setattr(samgeo_runner.subprocess, "run", lambda *a, **k: called.append(a))
    outcome = samgeo_runner.run_request(tmp_path, folder)
    assert outcome["returncode"] == 2 and not called
    assert json.loads((folder / iso.RESULT_NAME).read_text())["reason"] == "invalid_request"


def test_runner_runs_worker_offline_without_application_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:supersecret@db/x")
    monkeypatch.setenv("SECRET_KEY", "supersecret")
    folder = _job(tmp_path, mode="automatic", prompt="", confidence=0.5)
    seen = {}

    def fake_run(command, **kwargs):
        seen.update(command=command, env=kwargs["env"], timeout=kwargs["timeout"], cwd=kwargs["cwd"])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(samgeo_runner.subprocess, "run", fake_run)
    outcome = samgeo_runner.run_request(tmp_path, folder, python="/opt/samgeo/bin/python")
    assert outcome["returncode"] == 0
    assert seen["env"]["HF_HUB_OFFLINE"] == "1" and seen["env"]["TRANSFORMERS_OFFLINE"] == "1"
    assert not any("supersecret" in value for value in seen["env"].values())
    assert "DATABASE_URL" not in seen["env"] and "SECRET_KEY" not in seen["env"]
    assert seen["timeout"] == iso.RUN_TIMEOUT_SECONDS
    assert seen["command"][0] == "/opt/samgeo/bin/python"


def test_runner_reports_timeout(tmp_path, monkeypatch):
    folder = _job(tmp_path, mode="automatic", prompt="", confidence=0.5)

    def slow(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(samgeo_runner.subprocess, "run", slow)
    assert samgeo_runner.run_request(tmp_path, folder)["returncode"] == 124


def test_pending_folders_skips_finished_and_unrelated(tmp_path):
    waiting = _job(tmp_path, mode="automatic", prompt="", confidence=0.5)
    done = _job(tmp_path, mode="automatic", prompt="", confidence=0.5)
    (done / iso.RESULT_NAME).write_text("{}")
    (tmp_path / "checkpoints").mkdir()
    assert samgeo_runner.pending_folders(tmp_path) == [waiting]


def test_api_waits_for_runner_result(tmp_path):
    folder = tmp_path / str(uuid4())
    folder.mkdir()

    def runner():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not (folder / iso.REQUEST_NAME).exists():
            time.sleep(0.05)
        iso._atomic_write(folder / iso.RESULT_NAME, {"returncode": 0})

    thread = threading.Thread(target=runner)
    thread.start()
    outcome = iso.submit_and_wait(tmp_path, folder, mode="automatic", prompt="", confidence=0.5, timeout=10)
    thread.join()
    assert outcome == {"returncode": 0}


def test_api_gives_up_when_runner_never_answers(tmp_path, monkeypatch):
    folder = tmp_path / str(uuid4())
    folder.mkdir()
    monkeypatch.setattr(iso, "POLL_SECONDS", 0.01)
    with pytest.raises(subprocess.TimeoutExpired):
        iso.submit_and_wait(tmp_path, folder, mode="automatic", prompt="", confidence=0.5, timeout=0.1)
    assert not (folder / iso.REQUEST_NAME).exists()


def test_production_compose_isolates_the_runner():
    import yaml
    compose = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8"))
    runner = compose["services"]["samgeo-runner"]
    assert runner["network_mode"] == "none"
    assert runner["read_only"] is True
    assert runner["cap_drop"] == ["ALL"] and "no-new-privileges:true" in runner["security_opt"]
    assert "env_file" not in runner
    assert runner["volumes"] == ["./var/samgeo:/app/var/samgeo"]
    assert {"mem_limit", "pids_limit", "cpus"} <= set(runner)
    environment = runner["environment"]
    assert not {"DATABASE_URL", "SECRET_KEY"} & set(environment)
    assert compose["services"]["api"]["environment"]["SAMGEO_ISOLATION"] == "container"
