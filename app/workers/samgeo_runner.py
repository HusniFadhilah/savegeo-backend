"""SamGeo runner: ``python -m app.workers.samgeo_runner``.

Runs inside the ``samgeo-runner`` container, which has no network, no application
secrets, and a read-only root filesystem. It serves one request at a time from the
shared ``var/samgeo`` directory and never imports application code that touches the
database or provider credentials.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from app.services import samgeo_isolation as iso

logger = logging.getLogger("samgeo.runner")
ROOT = Path(__file__).resolve().parents[2]
JOB_ROOT = ROOT / "var" / "samgeo"
WORKER = ROOT / "app" / "services" / "samgeo_worker.py"
_OFFLINE = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}


def _python() -> str:
    return os.getenv("SAMGEO_PYTHON") or sys.executable


def _environment(checkpoint_dir: Path) -> dict[str, str]:
    from app.core.model_worker import model_worker_environment
    return {**model_worker_environment(checkpoint_dir), **_OFFLINE}


def _write_result(folder: Path, value: dict) -> None:
    iso._atomic_write(folder / iso.RESULT_NAME, value)


def run_request(job_root: Path, folder: Path, *, timeout: int = iso.RUN_TIMEOUT_SECONDS,
                python: str | None = None) -> dict:
    """Process one job folder and record its outcome in ``result.json``."""
    try:
        request = json.loads((folder / iso.REQUEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        request = None
    safe = iso.validated_request(job_root, folder, request)
    if safe is None:
        outcome = {"returncode": 2, "reason": "invalid_request"}
        _write_result(folder, outcome)
        return outcome
    checkpoint_dir = job_root / "checkpoints"
    command = [python or _python(), str(WORKER), str(folder / "input.tif"), str(folder / "mask.tif"),
               str(checkpoint_dir), safe["mode"], safe["prompt"], str(safe["confidence"])]
    try:
        completed = subprocess.run(
            command, cwd=str(folder), env=_environment(checkpoint_dir), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        digest = hashlib.sha256((completed.stderr or "").encode("utf-8", errors="replace")).hexdigest()[:16]
        outcome = {"returncode": completed.returncode, "stderr_sha256": digest}
    except subprocess.TimeoutExpired:
        outcome = {"returncode": 124, "reason": "timeout"}
    except OSError as exc:
        logger.error("SamGeo worker could not start exception_type=%s", type(exc).__name__)
        outcome = {"returncode": 127, "reason": "start_failed"}
    _write_result(folder, outcome)
    return outcome


def pending_folders(job_root: Path) -> list[Path]:
    found = []
    try:
        entries = sorted(job_root.iterdir(), key=lambda p: p.stat().st_mtime)
    except OSError:
        return []
    for folder in entries:
        if folder.is_dir() and not folder.is_symlink() and (folder / iso.REQUEST_NAME).exists() \
                and not (folder / iso.RESULT_NAME).exists():
            found.append(folder)
    return found


def serve(job_root: Path = JOB_ROOT, poll_interval: float = 2.0, stop: Callable[[], bool] | None = None) -> None:
    job_root.mkdir(parents=True, exist_ok=True)
    while not (stop and stop()):
        iso.touch_heartbeat(job_root)
        pending = pending_folders(job_root)
        if not pending:
            time.sleep(poll_interval)
            continue
        folder = pending[0]
        logger.info("SamGeo runner job=%s start", folder.name)
        outcome = run_request(job_root, folder)
        logger.info("SamGeo runner job=%s returncode=%s", folder.name, outcome.get("returncode"))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--poll-interval", type=float, default=2.0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    stopping = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stopping.update(flag=True))
    serve(poll_interval=args.poll_interval, stop=lambda: stopping["flag"])


if __name__ == "__main__":
    main()
