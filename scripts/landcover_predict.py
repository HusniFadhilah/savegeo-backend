"""Run a trained embedding classifier or exported segmentation head on a raster.

Input is a georeferenced feature stack in the band's documented order. This
does not turn an untrained foundation backbone into a land-cover classifier.
TorchScript wrappers must accept NCHW tensors and return N,K,H,W logits;
ONNX classifiers must return class labels and per-class probabilities.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from pathlib import Path

import numpy as np
import rasterio
from rasterio.shutil import copy as raster_copy
from rasterio.windows import Window


def digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--schema", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--backend", choices=["onnx", "torchscript"], required=True)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--tile-size", type=int, default=256)
    parser.add_argument("--halo", type=int, default=32)
    parser.add_argument("--device", default="cpu")
    args = parser.parse_args()
    if args.tile_size < 32 or args.halo < 0 or args.output.exists():
        parser.error("tile-size >=32, halo >=0, and a new output path are required")
    schema = json.loads(args.schema.read_text(encoding="utf-8"))
    codes = np.asarray(schema["class_codes"], dtype=np.int32)
    bands = schema["bands"]
    if len(codes) < 2 or len(set(codes)) != len(codes) or np.any((codes < 0) | (codes >= 1000)):
        parser.error("class_codes must contain unique raw codes from 0 to 999")
    if not bands or any(type(band) is not int or band < 1 for band in bands):
        parser.error("bands must contain 1-based raster band indexes")
    if not schema.get("model_version") or not schema.get("accuracy_note"):
        parser.error("schema requires model_version and an honest accuracy_note")
    mean = np.asarray(schema["mean"], dtype=np.float32)[:, None, None]
    std = np.asarray(schema["std"], dtype=np.float32)[:, None, None]
    if len(mean) != len(bands) or len(std) != len(bands) or np.any(std <= 0):
        parser.error("mean/std must match the trained model's input bands; std must be positive")
    if args.backend == "onnx":
        from app.inference.safe_model import validate_onnx
        import onnxruntime as ort
        if args.model.suffix.lower() != ".onnx" or args.model.is_symlink():
            parser.error("ONNX backend requires a regular .onnx file")
        raw_model = args.model.read_bytes()
        validate_onnx(raw_model)
        model = ort.InferenceSession(raw_model, providers=["CPUExecutionProvider"])
        input_names = model.get_inputs()
        if len(input_names) != 1 or len(input_names[0].shape) != 2 or input_names[0].shape[1] not in (None, len(bands)):
            parser.error("ONNX classifier must accept one [batch, band_count] input")
        model_input_name = input_names[0].name
    else:
        import torch
        model = torch.jit.load(str(args.model), map_location=args.device).eval()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(args.input) as source, tempfile.TemporaryDirectory(prefix="savegeo-lulc-", dir=args.output.parent) as directory:
        if source.crs is None or max(bands) > source.count:
            parser.error("input must have a CRS and all configured bands")
        profile = source.profile.copy()
        profile.update(driver="GTiff", count=2, dtype="float32", nodata=-9999, tiled=True, blockxsize=256, blockysize=256, compress="DEFLATE")
        temporary = Path(directory) / "prediction.tif"
        with rasterio.open(temporary, "w", **profile) as output:
            output.set_band_description(1, "landcover")
            output.set_band_description(2, "confidence")
            output.update_tags(model_version=schema["model_version"], source_year=args.year, accuracy_note=schema["accuracy_note"])
            for row in range(0, source.height, args.tile_size):
                for column in range(0, source.width, args.tile_size):
                    height, width = min(args.tile_size, source.height - row), min(args.tile_size, source.width - column)
                    halo = args.halo if args.backend == "torchscript" else 0
                    size = args.tile_size + 2 * halo
                    window = Window(column - halo, row - halo, size, size)
                    raw = source.read(bands, window=window, boundless=True, masked=True, out_dtype="float32")
                    valid = ~np.ma.getmaskarray(raw).any(axis=0) & np.isfinite(raw.filled(np.nan)).all(axis=0)
                    features = (raw.filled(0) * float(schema.get("scale", 1)) - mean) / std
                    features[:, ~valid] = 0
                    labels = np.full((size, size), -9999, dtype=np.float32)
                    confidence = np.full_like(labels, -9999)
                    if args.backend == "onnx":
                        if valid.any():
                            table = features[:, valid].T
                            results = model.run(None, {model_input_name: table.astype(np.float32, copy=False)})
                            label_result = np.asarray(results[0]).reshape(-1) if results else np.array([])
                            probability_result = results[-1] if len(results) > 1 else None
                            if isinstance(probability_result, list) and probability_result and isinstance(probability_result[0], dict):
                                row_labels, row_confidence = [], []
                                for index, probabilities in enumerate(probability_result):
                                    if not probabilities:
                                        raise ValueError("ONNX classifier returned an empty probability map")
                                    winner = max(probabilities, key=probabilities.get)
                                    row_labels.append(label_result[index] if label_result.size == len(probability_result) else int(winner))
                                    row_confidence.append(float(probabilities[winner]))
                                predicted, certainty = np.asarray(row_labels), np.asarray(row_confidence)
                            elif probability_result is not None:
                                probabilities = np.asarray(probability_result)
                                if probabilities.ndim != 2 or probabilities.shape[0] != table.shape[0]:
                                    raise ValueError("ONNX classifier returned invalid probabilities")
                                class_codes = np.asarray(schema.get("model_class_codes", codes[:probabilities.shape[1]]), dtype=np.int32)
                                if len(class_codes) != probabilities.shape[1] or not set(class_codes).issubset(set(codes)):
                                    raise ValueError("model_class_codes must match the ONNX probability columns")
                                winners = probabilities.argmax(axis=1)
                                predicted = label_result if label_result.size == table.shape[0] else class_codes[winners]
                                certainty = probabilities.max(axis=1)
                            else:
                                raise ValueError("ONNX classifier must return probabilities")
                            if not set(np.asarray(predicted).astype(int).tolist()).issubset(set(codes)):
                                raise ValueError("ONNX classifier returned class codes outside the schema")
                            labels[valid] = predicted
                            confidence[valid] = certainty
                    else:
                        with torch.inference_mode():
                            logits = model(torch.from_numpy(features[None]).to(args.device))
                            if logits.shape != (1, len(codes), size, size):
                                raise ValueError("Model must return N,K,H,W logits at the input resolution; export an upsampling wrapper if needed")
                            probabilities = logits.softmax(dim=1)
                            votes, indices = probabilities.max(dim=1)
                            labels[valid] = codes[indices[0].cpu().numpy()[valid]]
                            confidence[valid] = votes[0].cpu().numpy()[valid]
                    core = (slice(halo, halo + height), slice(halo, halo + width))
                    output.write(np.stack([labels[core], confidence[core]]), window=Window(column, row, width, height))
        raster_copy(temporary, args.output, driver="COG", compress="DEFLATE", overview_resampling="NEAREST")
    provenance = {"model_version": schema["model_version"], "year": args.year, "backend": args.backend,
                  "model_sha256": digest(args.model), "schema_sha256": digest(args.schema),
                  "input": str(args.input), "class_codes": codes.tolist(), "bands": ["landcover", "confidence"],
                  "accuracy_note": schema["accuracy_note"], "confidence_calibrated": False}
    args.output.with_suffix(".json").write_text(json.dumps(provenance, indent=2), encoding="utf-8")
    print(json.dumps({"output": str(args.output), "model_version": schema["model_version"], "year": args.year}))


if __name__ == "__main__":
    main()
