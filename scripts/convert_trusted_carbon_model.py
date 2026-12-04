"""Convert one independently hash-verified legacy pickle in a disposable sandbox.

The host process never imports joblib or parses the pickle. Build a local image
from the backend Dockerfile first, then run this helper with the trusted SHA-256
from an independently verified source. Never convert user-uploaded artifacts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _mount_path(path: Path) -> str:
    # Docker Desktop accepts slash-separated drive paths in bind-mount specs.
    return path.resolve().as_posix()


def convert(path: Path, expected_sha256: str, sandbox_image: str | None = None) -> dict:
    source = path.resolve(strict=True)
    if path.is_symlink() or source.suffix.lower() != ".pkl" or not source.is_file():
        raise ValueError("Expected a regular legacy .pkl file")
    expected = expected_sha256.lower()
    if len(expected) != 64 or any(char not in "0123456789abcdef" for char in expected):
        raise ValueError("Expected SHA-256 must contain 64 hexadecimal characters")
    if _digest(source) != expected:
        raise ValueError("Legacy model checksum mismatch")
    metadata_path = source.with_suffix(".json")
    if metadata_path.is_symlink() or not metadata_path.is_file():
        raise ValueError("A regular JSON metadata sidecar is required")
    metadata_backup = metadata_path.with_suffix(".legacy.json")
    if metadata_backup.exists() or metadata_backup.is_symlink():
        raise ValueError("Original metadata backup already exists; refusing to overwrite")
    output_path = source.with_suffix(".onnx")
    if output_path.exists() or output_path.is_symlink():
        raise ValueError("ONNX export already exists; refusing to overwrite")

    image = sandbox_image or os.environ.get("SAVEGEO_MODEL_CONVERTER_IMAGE", "savegeo-backend:local")
    with tempfile.TemporaryDirectory(prefix="savegeo-model-conversion-") as temporary:
        temporary_dir = Path(temporary).resolve()
        input_dir = temporary_dir / "input"
        output_dir = temporary_dir / "output"
        input_dir.mkdir(mode=0o755)
        output_dir.mkdir(mode=0o777)
        input_dir.chmod(0o755)
        output_dir.chmod(0o777)
        staged_model = input_dir / "model.pkl"
        staged_metadata = input_dir / "model.json"
        shutil.copyfile(source, staged_model)
        shutil.copyfile(metadata_path, staged_metadata)
        staged_model.chmod(0o444)
        staged_metadata.chmod(0o444)
        if _digest(staged_model) != expected:
            raise ValueError("Legacy model changed while preparing the isolated input")
        image_info = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", image],
            check=False, capture_output=True, text=True, timeout=30,
        )
        image_id = image_info.stdout.strip()
        if image_info.returncode or not image_id.startswith("sha256:"):
            raise RuntimeError("Local conversion image is unavailable; build and inspect the approved backend image first")
        command = [
            "docker", "run", "--rm", "--pull=never", "--network=none", "--read-only",
            "--security-opt=no-new-privileges", "--cap-drop=ALL", "--pids-limit=64",
            "--memory=2g", "--cpus=2", "--user=10001:10001",
            "--ulimit=nofile=64:64", "--tmpfs=/tmp:rw,noexec,nosuid,size=64m",
            "--mount", f"type=bind,source={_mount_path(input_dir)},target=/input,readonly",
            "--mount", f"type=bind,source={_mount_path(output_dir)},target=/output",
            image_id, "python", "-m", "scripts.model_conversion_worker",
            "--sha256", expected,
        ]
        result = subprocess.run(command, check=False, capture_output=True, text=True, timeout=900)
        if result.returncode:
            raise RuntimeError(f"Isolated conversion failed: {result.stderr[-2000:]}")
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Isolated converter did not return a valid report") from exc
        converted = output_dir / "model.onnx"
        converted_metadata = output_dir / "model.json"
        if (converted.is_symlink() or converted_metadata.is_symlink()
                or not converted.is_file() or not converted_metadata.is_file()):
            raise RuntimeError("Isolated converter did not produce both ONNX and metadata files")
        from app.inference.safe_model import validate_onnx
        converted_bytes = converted.read_bytes()
        validate_onnx(converted_bytes)
        converted_record = json.loads(converted_metadata.read_text(encoding="utf-8"))
        converted_digest = hashlib.sha256(converted_bytes).hexdigest()
        if converted_record.get("format") != "onnx" or converted_record.get("artifact_sha256") != converted_digest:
            raise RuntimeError("Isolated converter output metadata did not match the ONNX artifact")
        shutil.copyfile(metadata_path, metadata_backup)
        shutil.copyfile(converted, output_path)
        try:
            shutil.copyfile(converted_metadata, metadata_path)
        except Exception:
            output_path.unlink(missing_ok=True)
            shutil.copyfile(metadata_backup, metadata_path)
            raise
        report.update({
            "model": source.name,
            "legacy_sha256": expected,
            "onnx_sha256": converted_digest,
            "sandbox_image_id": image_id,
        })
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--sandbox-image")
    args = parser.parse_args()
    print(json.dumps(convert(args.path, args.sha256, args.sandbox_image), indent=2))
