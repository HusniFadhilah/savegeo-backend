"""Bounded parser and numeric evaluator for SaveGeo's exported EE tree data.

No Python object deserialization occurs. The supported grammar is the numeric
R-tree subset emitted by carbon_saved_models.tree_string, not arbitrary R code.
"""
from __future__ import annotations

import json
import math
import re

MAX_BYTES = 32 * 1024 * 1024
MAX_TREES = 256
MAX_NODES = 150_000
MAX_DEPTH = 24
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
LINE = re.compile(rf"^\s*(\d+)\) (?:(root)|([A-Za-z_][A-Za-z_0-9]*)(<=|>)({NUMBER})) (\d+) ({NUMBER}) ({NUMBER})( \*)?$")


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate ensemble JSON key")
        result[key] = value
    return result


def parse_ensemble(raw: bytes, feature_names: list[str]) -> tuple[dict, list[dict]]:
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("Ensemble must be between 1 byte and 32 MiB")
    if not feature_names or len(feature_names) > 512 or len(set(feature_names)) != len(feature_names):
        raise ValueError("Unique ordered features are required")
    artifact = json.loads(raw, object_pairs_hook=_pairs)
    if not isinstance(artifact, dict):
        raise ValueError("Ensemble must be an object")
    algorithm = artifact.get("algorithm")
    if algorithm not in {"random_forest", "extra_trees", "gradient_boosting"}:
        raise ValueError("Unsupported ensemble algorithm")
    allowed = {"algorithm", "trees"}
    if algorithm == "gradient_boosting":
        allowed |= {"initial_prediction", "learning_rate"}
        for key in ("initial_prediction", "learning_rate"):
            value = artifact.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("Invalid boosting parameter")
        if not 0 < artifact["learning_rate"] <= 1:
            raise ValueError("Invalid boosting learning rate")
    if set(artifact) != allowed:
        raise ValueError("Unexpected ensemble fields")
    trees = artifact.get("trees")
    if not isinstance(trees, list) or not 1 <= len(trees) <= MAX_TREES:
        raise ValueError("Invalid ensemble tree count")
    parsed, total = [], 0
    features = set(feature_names)
    for tree in trees:
        if not isinstance(tree, str) or len(tree) > MAX_BYTES:
            raise ValueError("Invalid tree text")
        nodes = {}
        for line in tree.splitlines():
            total += 1
            if total > MAX_NODES:
                raise ValueError("Ensemble node budget exceeded")
            match = LINE.fullmatch(line)
            if not match:
                raise ValueError("Invalid numeric tree grammar")
            number, root, feature, sign, threshold, count, loss, value, leaf = match.groups()
            number = int(number)
            if number < 1 or number.bit_length() - 1 > MAX_DEPTH or number in nodes:
                raise ValueError("Invalid node identity or depth")
            if bool(root) != (number == 1) or (feature and feature not in features):
                raise ValueError("Invalid root or unknown feature")
            numbers = [float(loss), float(value)] + ([float(threshold)] if threshold else [])
            if not all(math.isfinite(item) for item in numbers):
                raise ValueError("Non-finite tree value")
            if number > 1 and sign != ("<=" if number % 2 == 0 else ">"):
                raise ValueError("Invalid branch direction")
            nodes[number] = {"feature": feature, "threshold": float(threshold) if threshold else None,
                             "value": float(value), "leaf": bool(leaf)}
        if 1 not in nodes:
            raise ValueError("Missing root")
        for number, node in nodes.items():
            if number > 1 and number // 2 not in nodes:
                raise ValueError("Disconnected tree node")
            left, right = nodes.get(number * 2), nodes.get(number * 2 + 1)
            if node["leaf"]:
                if left or right:
                    raise ValueError("Leaf has children")
            elif not left or not right or (left["feature"], left["threshold"]) != (right["feature"], right["threshold"]):
                raise ValueError("Incomplete or inconsistent split")
        parsed.append(nodes)
    return artifact, parsed


def predict_ensemble(raw: bytes, feature_names: list[str], values):
    """Match serving's float32 inputs, forest averaging, boosting and max(0)."""
    import numpy as np

    artifact, trees = parse_ensemble(raw, feature_names)
    matrix = np.asarray(values, dtype=np.float32).astype(np.float64)
    if matrix.ndim != 2 or matrix.shape[1] != len(feature_names) or not np.isfinite(matrix).all():
        raise ValueError("Invalid ensemble input matrix")
    indices = {name: index for index, name in enumerate(feature_names)}
    result = np.zeros(len(matrix), dtype=np.float64)
    for nodes in trees:
        predictions = np.empty(len(matrix), dtype=np.float64)
        pending = [(1, np.arange(len(matrix)))]
        while pending:
            number, rows = pending.pop()
            if not len(rows):
                continue
            node = nodes[number]
            if node["leaf"]:
                predictions[rows] = node["value"]
            else:
                split = nodes[number * 2]
                goes_left = matrix[rows, indices[split["feature"]]] <= split["threshold"]
                pending.extend([(number * 2, rows[goes_left]), (number * 2 + 1, rows[~goes_left])])
        result += predictions
    if artifact["algorithm"] == "gradient_boosting":
        result = artifact["initial_prediction"] + result * artifact["learning_rate"]
    else:
        result /= len(trees)
    return np.maximum(result, 0)
