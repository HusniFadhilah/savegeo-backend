"""Hand SamGeo inference to a separate, network-less container through the job directory.

In production the API container does not run third-party model code. It writes the
already-cropped raster and a small ``request.json`` into the job folder, and a
dedicated ``samgeo-runner`` container (no network, no application secrets, read-only
root filesystem) picks the request up, runs the model, and writes ``result.json``.
The two containers share only ``var/samgeo``.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import time
from pathlib import Path
from uuid import UUID

ISOLATION_ENV = "SAMGEO_ISOLATION"
HEARTBEAT_NAME = "runner.heartbeat"
REQUEST_NAME = "request.json"
RESULT_NAME = "result.json"
HEARTBEAT_MAX_AGE_SECONDS = 30.0
RUN_TIMEOUT_SECONDS = 900
ALLOWED_MODES = frozenset({"automatic", "prompt_based"})
MAX_PROMPT_LENGTH = 500
POLL_SECONDS = 1.0


def container_isolation_enabled() -> bool:
    return os.getenv(ISOLATION_ENV, "").strip().lower() == "container"


def _atomic_write(path: Path, value: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def touch_heartbeat(job_root: Path) -> None:
    _atomic_write(job_root / HEARTBEAT_NAME, {"time": time.time()})


def runner_alive(job_root: Path, *, now: float | None = None) -> bool:
    try:
        stamp = float(json.loads((job_root / HEARTBEAT_NAME).read_text(encoding="utf-8"))["time"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return (time.time() if now is None else now) - stamp <= HEARTBEAT_MAX_AGE_SECONDS


def validated_request(job_root: Path, folder: Path, request: object) -> dict | None:
    """Return a safe copy of a job request, or None when anything is out of bounds.

    The runner treats the shared directory as untrusted input: the folder must be a
    UUID directly under the job root, the raster must be a regular file inside it,
    and every argument is re-checked against the same limits the API enforces.
    """
    try:
        UUID(folder.name)
        if folder.parent.resolve() != job_root.resolve() or folder.is_symlink():
            return None
        source = folder / "input.tif"
        if source.is_symlink() or not source.is_file():
            return None
        if not isinstance(request, dict):
            return None
        mode = request.get("mode")
        prompt = request.get("prompt", "")
        confidence = request.get("confidence")
        if mode not in ALLOWED_MODES or not isinstance(prompt, str) or len(prompt) > MAX_PROMPT_LENGTH:
            return None
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            return None
        if not math.isfinite(confidence) or not 0 <= confidence <= 1:
            return None
        if mode == "prompt_based" and not prompt.strip():
            return None
    except (ValueError, OSError):
        return None
    return {"mode": mode, "prompt": prompt, "confidence": float(confidence)}


def submit_and_wait(job_root: Path, folder: Path, *, mode: str, prompt: str, confidence: float,
                    timeout: float = RUN_TIMEOUT_SECONDS + 30) -> dict:
    """Queue one request for the runner and block until it reports a result."""
    _atomic_write(folder / REQUEST_NAME, {"mode": mode, "prompt": prompt, "confidence": confidence})
    result_path = folder / RESULT_NAME
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result_path.exists():
            try:
                return json.loads(result_path.read_text(encoding="utf-8"))
            except ValueError:
                pass  # partially visible file; the runner writes it atomically, so retry
        time.sleep(POLL_SECONDS)
    (folder / REQUEST_NAME).unlink(missing_ok=True)
    raise subprocess.TimeoutExpired("samgeo-runner", timeout)
