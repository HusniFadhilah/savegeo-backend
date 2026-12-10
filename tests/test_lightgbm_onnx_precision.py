import numpy as np
import pytest


def test_lightgbm_onnx_preserves_double_precision_tree_splits(tmp_path):
    lightgbm = pytest.importorskip('lightgbm')
    pytest.importorskip('onnxmltools')
    pytest.importorskip('onnxruntime')
    from app.inference.safe_model import OnnxRegressor, export_estimator

    x = np.linspace(-3, 3, 200, dtype=np.float64).reshape(-1, 1)
    y = np.where(x[:, 0] <= 0.137, 5.0, 40.0)
    model = lightgbm.LGBMRegressor(n_estimators=5, num_leaves=4, min_child_samples=1,
                                   learning_rate=0.4, verbosity=-1, n_jobs=1)
    model.fit(x, y)
    thresholds = []

    def collect(node):
        if 'leaf_value' in node:
            return
        thresholds.append(float(node['threshold']))
        collect(node['left_child'])
        collect(node['right_child'])

    for tree in model.booster_.dump_model()['tree_info']:
        collect(tree['tree_structure'])
    assert thresholds
    probes = np.asarray([value for threshold in thresholds for value in
                         (np.nextafter(threshold, -np.inf), threshold,
                          np.nextafter(threshold, np.inf))], dtype=np.float64).reshape(-1, 1)
    path = tmp_path / 'lightgbm.onnx'
    export_estimator(model, path, n_features=1)
    loaded = OnnxRegressor(path.read_bytes(), {})
    assert loaded.dtype == np.float64
    np.testing.assert_allclose(loaded.predict(probes), model.predict(probes), rtol=1e-4, atol=1e-3)


def test_lightgbm_precision_rejects_unsupported_split():
    onnx = pytest.importorskip('onnx')
    from app.inference.safe_model import _preserve_lightgbm_split_precision

    node = onnx.helper.make_node(
        'TreeEnsembleRegressor', ['input'], ['output'], domain='ai.onnx.ml',
        nodes_treeids=[0], nodes_nodeids=[0], nodes_featureids=[0], nodes_modes=['BRANCH_EQ'],
        nodes_truenodeids=[1], nodes_falsenodeids=[2], nodes_values=[1.0],
    )
    x = onnx.helper.make_tensor_value_info('input', onnx.TensorProto.FLOAT, [None, 1])
    y = onnx.helper.make_tensor_value_info('output', onnx.TensorProto.FLOAT, [None, 1])
    graph = onnx.helper.make_model(onnx.helper.make_graph([node], 'test', [x], [y]))

    class Booster:
        def dump_model(self):
            return {'tree_info': [{'tree_index': 0, 'tree_structure': {
                'decision_type': '==', 'split_feature': 0, 'threshold': 1.0}}]}

    with pytest.raises(ValueError, match='Unsupported LightGBM split criterion'):
        _preserve_lightgbm_split_precision(graph, Booster())
