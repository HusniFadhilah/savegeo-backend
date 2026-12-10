"""Data-only regression persistence; never deserialize Python objects at runtime."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import tempfile
from app.core.isolated_process import run_isolated



def validate_onnx(raw: bytes):
    import onnx
    if len(raw) > 128 * 1024 * 1024:
        raise ValueError("Model exceeds 128 MiB")
    graph = onnx.load_model_from_string(raw)
    if graph.functions or len(graph.graph.node) > 200_000:
        raise ValueError("Model graph exceeds the supported execution contract")
    for tensor in graph.graph.initializer:
        if tensor.external_data or tensor.data_location == onnx.TensorProto.EXTERNAL:
            raise ValueError("External model data is not allowed")
    for node in graph.graph.node:
        if node.domain not in {"", "ai.onnx", "ai.onnx.ml"}:
            raise ValueError("Custom model operators are not allowed")
        for attribute in node.attribute:
            if attribute.type in {onnx.AttributeProto.GRAPH, onnx.AttributeProto.GRAPHS}:
                raise ValueError("Nested executable graphs are not supported")
            if attribute.type == onnx.AttributeProto.TENSOR and attribute.t.external_data:
                raise ValueError("External model data is not allowed")
    onnx.checker.check_model(graph)
    return graph


class OnnxRegressor:
    def __init__(self, raw: bytes, metadata: dict):
        if len(raw) > 128 * 1024 * 1024:
            raise ValueError("Model exceeds 128 MiB")
        self.raw = raw
        with tempfile.TemporaryDirectory(prefix="savegeo-model-") as directory:
            path = Path(directory) / "model.onnx"
            path.write_bytes(raw)
            info = run_isolated("onnx-inspect", {"model": str(path)}, timeout=60)
        self.dtype = np.float64 if info["dtype"] == "float64" else np.float32
        linear = metadata.get("linear_parameters")
        if isinstance(linear, dict):
            self.coef_ = np.asarray(linear["coef"], dtype=float)
            self.intercept_ = float(linear["intercept"])

    def predict(self, X):
        values = np.asarray(X, dtype=self.dtype)
        if values.ndim != 2 or values.size > 20_000_000 or not np.isfinite(values).all():
            raise ValueError("Expected a finite bounded feature matrix")
        with tempfile.TemporaryDirectory(prefix="savegeo-predict-") as directory:
            root = Path(directory)
            (root / "model.onnx").write_bytes(self.raw)
            np.save(root / "input.npy", values, allow_pickle=False)
            run_isolated("onnx-predict", {"model": str(root / "model.onnx"),
                "input": str(root / "input.npy"), "output": str(root / "output.npy")}, timeout=120)
            output = np.load(root / "output.npy", allow_pickle=False).reshape(-1)
        if output.size != values.shape[0] or not np.isfinite(output).all():
            raise ValueError("Model returned invalid predictions")
        return output


def _preserve_lightgbm_split_precision(graph, model) -> None:
    """Retain numeric LightGBM split thresholds and inputs as float64.

    The default converter uses float32 thresholds and inputs; rounding either
    can select a different branch. Reject graph layouts that cannot be mapped
    back to the exact source tree instead of silently exporting an approximation.
    """
    from onnx import TensorProto, helper, numpy_helper

    nodes = [node for node in graph.graph.node
             if node.domain == 'ai.onnx.ml' and node.op_type == 'TreeEnsembleRegressor']
    if len(nodes) != 1 or len(graph.graph.input) != 1:
        raise ValueError('Unsupported LightGBM ONNX graph layout')
    node = nodes[0]
    attrs = {attr.name: helper.get_attribute_value(attr) for attr in node.attribute}
    required = {'nodes_treeids', 'nodes_nodeids', 'nodes_featureids', 'nodes_modes',
                'nodes_truenodeids', 'nodes_falsenodeids', 'nodes_values'}
    if not required.issubset(attrs):
        raise ValueError('LightGBM ONNX graph is missing tree attributes')
    keys = list(zip(attrs['nodes_treeids'], attrs['nodes_nodeids']))
    indices = {(int(tree_id), int(node_id)): i for i, (tree_id, node_id) in enumerate(keys)}
    if len(indices) != len(keys):
        raise ValueError('Duplicate LightGBM ONNX tree nodes')
    threshold_values = np.zeros(len(keys), dtype=np.float64)
    visited = set()

    def visit(tree_id, node_id, original):
        key = (tree_id, node_id)
        if key in visited or key not in indices:
            raise ValueError('LightGBM ONNX tree structure does not match source')
        visited.add(key)
        index = indices[key]
        mode = attrs['nodes_modes'][index].decode('ascii')
        if 'leaf_value' in original:
            if mode != 'LEAF':
                raise ValueError('LightGBM ONNX leaf does not match source')
            return
        if original.get('decision_type') != '<=' or mode != 'BRANCH_LEQ':
            raise ValueError('Unsupported LightGBM split criterion')
        if int(attrs['nodes_featureids'][index]) != original['split_feature']:
            raise ValueError('LightGBM ONNX split feature does not match source')
        threshold = original['threshold']
        if not isinstance(threshold, (int, float)) or not np.isfinite(threshold):
            raise ValueError('Unsupported LightGBM split threshold')
        threshold_values[index] = threshold
        visit(tree_id, int(attrs['nodes_truenodeids'][index]), original['left_child'])
        visit(tree_id, int(attrs['nodes_falsenodeids'][index]), original['right_child'])

    booster = getattr(model, 'booster_', model)
    trees = booster.dump_model()['tree_info']
    for tree_id, tree in enumerate(trees):
        if tree.get('tree_index') != tree_id:
            raise ValueError('Unexpected LightGBM tree order')
        visit(tree_id, 0, tree['tree_structure'])
    if len(visited) != len(indices):
        raise ValueError('LightGBM ONNX graph has unexpected tree nodes')
    for attr in list(node.attribute):
        if attr.name == 'nodes_values':
            node.attribute.remove(attr)
    node.attribute.append(helper.make_attribute('nodes_values_as_tensor', numpy_helper.from_array(threshold_values)))
    graph.graph.input[0].type.tensor_type.elem_type = TensorProto.DOUBLE
    for opset in graph.opset_import:
        if opset.domain == 'ai.onnx.ml':
            opset.version = 3
            break
    else:
        raise ValueError('Missing ONNX ML operator set')


def export_estimator(model, path: Path, n_features: int) -> None:
    from skl2onnx import convert_sklearn
    from skl2onnx.common.data_types import FloatTensorType
    from sklearn.ensemble import HistGradientBoostingRegressor
    from skl2onnx.operator_converters.random_forest import convert_sklearn_random_forest_regressor_converter

    def convert_hist(scope, operator, container):
        # skl2onnx emits bools for an ONNX INTS attribute. Recent protobuf
        # versions correctly reject these. Normalize this one attribute on
        # the conversion-local container, without changing library globals.
        class ContainerAdapter:
            def __getattr__(self, name):
                return getattr(container, name)
            def add_node(self, *args, **kwargs):
                key = "nodes_missing_value_tracks_true"
                if key in kwargs:
                    kwargs[key] = [int(value) for value in kwargs[key]]
                return container.add_node(*args, **kwargs)
        return convert_sklearn_random_forest_regressor_converter(scope, operator, ContainerAdapter())

    if type(model).__module__.startswith(('lightgbm.', 'xgboost.')):
        from onnxmltools import convert_lightgbm, convert_xgboost
        from onnxmltools.convert.common.data_types import FloatTensorType as ExternalFloatTensorType
        converter = convert_lightgbm if type(model).__module__.startswith('lightgbm.') else convert_xgboost
        graph = converter(model, initial_types=[('features', ExternalFloatTensorType([None, n_features]))], target_opset=15)
        if type(model).__module__.startswith('lightgbm.'):
            _preserve_lightgbm_split_precision(graph, model)
    else:
        graph = convert_sklearn(model, initial_types=[("features", FloatTensorType([None, n_features]))],
            target_opset=17, custom_conversion_functions={HistGradientBoostingRegressor: convert_hist})
    raw = graph.SerializeToString()
    validate_onnx(raw)
    # Verify that the runtime accepts the result before replacing an existing export.
    OnnxRegressor(raw, {})
    temporary = path.with_suffix(".onnx.tmp")
    try:
        temporary.write_bytes(raw)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
