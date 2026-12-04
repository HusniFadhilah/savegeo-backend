"""Worker run only inside the disposable, offline model-conversion container."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import joblib
import numpy as np

from app.inference.carbon_model import CarbonEstimationModel


def _digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    source = Path("/input/model.pkl")
    metadata_path = Path("/input/model.json")
    output_path = Path("/output/model.onnx")
    output_metadata = Path("/output/model.json")
    if _digest(source) != args.sha256.lower():
        raise ValueError("Legacy model checksum changed before isolated conversion")
    metadata = json.loads(metadata_path.read_text(encoding="utf8"))
    if not isinstance(metadata, dict) or not isinstance(metadata.get("algorithm"), str):
        raise ValueError("Legacy metadata must declare a supported algorithm")

    # This is the only joblib.load call in the repository. The parent mounts the
    # source and sidecar read-only and starts this worker with no network/caps.
    saved = joblib.load(source)  # nosec B301 - isolated offline conversion worker
    if not isinstance(saved, dict) or not all(key in saved for key in ("model", "scaler", "feature_names")):
        raise ValueError("Unsupported legacy carbon model payload")
    features = saved["feature_names"]
    if not isinstance(features, list) or not features or len(features) > 512:
        raise ValueError("Legacy model feature list is invalid")

    instance = CarbonEstimationModel(metadata["algorithm"])
    instance.model, instance.scaler = saved["model"], saved["scaler"]
    instance.feature_names = features
    instance.metadata = metadata
    matrix = np.random.default_rng(42).normal(size=(256, len(features)))
    if hasattr(instance.scaler, "mean_"):
        matrix = matrix * instance.scaler.scale_ + instance.scaler.mean_
    expected = instance.predict(matrix)
    instance.metadata["legacy_sha256"] = args.sha256.lower()
    instance.save(str(output_path))
    loaded = CarbonEstimationModel.load(str(output_path))
    result = loaded.predict(matrix)
    np.testing.assert_allclose(result, expected, rtol=1e-4, atol=1e-3)
    output_metadata.write_text(json.dumps(loaded.metadata, indent=2), encoding="utf8")
    print(json.dumps({
        "samples": 256,
        "max_absolute_error": float(np.max(np.abs(result - expected))),
        "onnx_sha256": _digest(output_path),
    }))


if __name__ == "__main__":
    main()
