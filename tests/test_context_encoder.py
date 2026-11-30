"""A real ONNX graph exposes prefix, truncation and unnormalized output policy."""
from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pytest
from onnx import TensorProto, helper, save
from tokenizers import Tokenizer, models, pre_tokenizers


@pytest.fixture
def contextual_model(tmp_path):
    root = tmp_path / ('b' * 40)
    (root / 'onnx').mkdir(parents=True)
    t = Tokenizer(models.WordLevel({'[UNK]': 0, 'find': 1, 'red': 2, '[PAD]': 3}, unk_token='[UNK]'))
    t.pre_tokenizer = pre_tokenizers.Whitespace()
    t.enable_padding(pad_id=3, pad_token='[PAD]')
    t.save(str(root / 'tokenizer.json'))
    nodes = [helper.make_node('ReduceSum', ['input_ids', 'axes'], ['ids'], keepdims=1),
             helper.make_node('ReduceSum', ['attention_mask', 'axes'], ['mask'], keepdims=1),
             helper.make_node('Cast', ['ids'], ['x'], to=TensorProto.FLOAT),
             helper.make_node('Cast', ['mask'], ['y'], to=TensorProto.FLOAT),
             helper.make_node('Concat', ['x', 'y', 'zeros'], ['sentence_embedding'], axis=1)]
    initializers = [helper.make_tensor('axes', TensorProto.INT64, [1], [1]),
                    helper.make_tensor('zeros', TensorProto.FLOAT, [1, 766], [0.] * 766)]
    graph = helper.make_graph(nodes, 'raw-vector-probe', [
        helper.make_tensor_value_info(n, TensorProto.INT64, [1, 'tokens'])
        for n in ('input_ids', 'attention_mask')], [
        helper.make_tensor_value_info('sentence_embedding', TensorProto.FLOAT, [1, 768])], initializers)
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid('', 18)], ir_version=10)
    save(model, root / 'onnx/model.onnx')
    record = {'model_id': 'test/context', 'revision': root.name, 'artifacts': {
        name: {'bytes': (root / name).stat().st_size, 'sha256': hashlib.sha256((root / name).read_bytes()).hexdigest()}
        for name in ('onnx/model.onnx', 'tokenizer.json')}}
    return root, record


def test_real_context_graph_preserves_raw_output_prefix_and_batch1_policy(contextual_model):
    from ken.embedder.contextual_onnx import ContextModel, ContextEncoder
    from ken.model_assets import ModelAssets
    root, record = contextual_model
    definition = ContextModel(ModelAssets.from_dict(record), 'find ', 'test-source-projection')
    encoder = ContextEncoder(definition, snapshot=root)
    query = encoder.embed_query('red')
    passage = encoder.embed_passages(['red'])[0]
    np.testing.assert_array_equal(query[:2], [3., 2.])
    np.testing.assert_array_equal(passage[:2], [2., 1.])
    assert query.shape == (768,)
    assert np.count_nonzero(query[2:]) == 0
    assert encoder.providers == ('CPUExecutionProvider',)
    assert encoder.spec == definition.spec
    assert encoder.embed_passages([]) == []


def test_context_encoder_caps_tokens_at512_without_padding_into_vectors(contextual_model):
    from ken.embedder.contextual_onnx import ContextModel, ContextEncoder
    from ken.model_assets import ModelAssets
    root, record = contextual_model
    encoder = ContextEncoder(ContextModel(ModelAssets.from_dict(record), 'find ', 'projection'), snapshot=root)
    np.testing.assert_array_equal(encoder.embed_passages(['red ' * 1000])[0][:2], [1024., 512.])
    np.testing.assert_array_equal(encoder.embed_passages(['red', 'red red'])[0][:2], [2., 1.])


def test_context_asset_corruption_is_rejected_before_session_creation(contextual_model):
    from ken.embedder.contextual_onnx import ContextModel, ContextEncoder
    from ken.model_assets import ModelAssets
    root, record = contextual_model
    (root / 'onnx/model.onnx').write_bytes(b'invalid graph')
    encoder = ContextEncoder(ContextModel(ModelAssets.from_dict(record), 'find ', 'projection'), snapshot=root)
    with pytest.raises(ValueError, match='artifact'):
        encoder.embed_query('red')


def test_context_model_identity_includes_projection_and_query_prefix(contextual_model):
    from ken.embedder.contextual_onnx import ContextModel
    from ken.model_assets import ModelAssets
    _, record = contextual_model
    assets = ModelAssets.from_dict(record)
    a = ContextModel(assets, 'find ', 'projection')
    b = ContextModel(assets, 'search ', 'projection')
    c = ContextModel(assets, 'find ', 'other-projection')
    assert len({a.spec, b.spec, c.spec}) == 3


def test_parallel_passage_encoding_matches_serial_order_and_deduplicates_tokens(
    contextual_model, monkeypatch
):
    from ken.embedder.contextual_onnx import ContextEncoder, ContextModel, passage_worker_count
    from ken.model_assets import ModelAssets

    root, record = contextual_model
    model = ContextModel(ModelAssets.from_dict(record), 'find ', 'projection')
    texts = [
        'red',
        'red ' * 600,
        'find red',
        'red',
        'red ' * 700,  # truncates to the same 512 tokens as 'red ' * 600
        'find find red',
    ]

    monkeypatch.setenv('KEN_CONTEXT_WORKERS', '1')
    assert passage_worker_count(len(texts)) == 1
    serial = ContextEncoder(model, snapshot=root).embed_passages(texts)

    monkeypatch.setenv('KEN_CONTEXT_WORKERS', '4')
    assert passage_worker_count(len(texts)) == 4
    encoder = ContextEncoder(model, snapshot=root)
    calls = 0
    original_run = encoder._run_tokens

    def counted_run(ids, attention_mask):
        nonlocal calls
        calls += 1
        return original_run(ids, attention_mask)

    monkeypatch.setattr(encoder, '_run_tokens', counted_run)
    parallel = encoder.embed_passages(texts)

    assert len(parallel) == len(serial) == len(texts)
    for expected, actual in zip(serial, parallel, strict=True):
        np.testing.assert_array_equal(actual, expected)
    # Two exact duplicates and two identical 512-token truncations collapse to 4 runs.
    assert calls == 4
    # Returned arrays for duplicate entries must not alias each other.
    parallel[0][0] = -1.0
    assert parallel[3][0] != -1.0


def test_dequantize_matmul_integer_graph_rewrites_dynamic_int8_and_rejects_fixed_batch(
    contextual_model, tmp_path
):
    import onnx
    import onnxruntime as ort
    from onnx import numpy_helper
    from ken.embedder.contextual_onnx import dequantize_matmul_integer_graph

    # Fixed batch=1 graph without MatMulInteger returns False.
    fixed_root, _ = contextual_model
    assert dequantize_matmul_integer_graph(fixed_root / 'onnx/model.onnx', tmp_path / 'skip.onnx') is False

    # Synthetic dynamic-batch DynamicQuantizeLinear + MatMulInteger graph.
    w_q = np.array([[1, -2, 3], [-4, 5, -6]], dtype=np.int8)
    w_zp = np.array(0, dtype=np.int8)
    w_scale = np.array(0.25, dtype=np.float32)
    nodes = [
        helper.make_node('DynamicQuantizeLinear', ['x'], ['x_q', 'x_s', 'x_zp'], name='dql'),
        helper.make_node('MatMulInteger', ['x_q', 'w_q', 'x_zp', 'w_zp'], ['y_i32'], name='mmi'),
        helper.make_node('Cast', ['y_i32'], ['y_f32'], to=TensorProto.FLOAT, name='cast'),
        helper.make_node('Mul', ['x_s', 'w_s'], ['s_mul'], name='smul'),
        helper.make_node('Mul', ['y_f32', 's_mul'], ['y'], name='omul'),
    ]
    inits = [
        numpy_helper.from_array(w_q, 'w_q'),
        numpy_helper.from_array(w_zp, 'w_zp'),
        numpy_helper.from_array(w_scale, 'w_s'),
    ]
    graph = helper.make_graph(
        nodes,
        'dyn-int8',
        [helper.make_tensor_value_info('x', TensorProto.FLOAT, ['batch', 2])],
        [helper.make_tensor_value_info('y', TensorProto.FLOAT, ['batch', 3])],
        inits,
    )
    src = tmp_path / 'src_int8.onnx'
    dst = tmp_path / 'dst_fp32.onnx'
    save(helper.make_model(graph, opset_imports=[helper.make_opsetid('', 18)], ir_version=10), src)

    assert dequantize_matmul_integer_graph(src, dst) is True
    assert dst.is_file() and dst.with_suffix('.sha256').is_file()
    rewritten = onnx.load(str(dst))
    assert [n.op_type for n in rewritten.graph.node] == ['MatMul']

    sess = ort.InferenceSession(str(dst), providers=['CPUExecutionProvider'])
    x = np.array([[1.0, 2.0], [-3.0, 4.0]], dtype=np.float32)
    out = sess.run(['y'], {'x': x})[0]
    expected = x @ ((w_q.astype(np.float32) - w_zp.astype(np.float32)) * w_scale)
    np.testing.assert_allclose(out, expected, rtol=1e-6, atol=1e-6)


def test_context_encoder_gpu_probe_failure_falls_back_cleanly_to_cpu(contextual_model, monkeypatch):
    from ken.embedder import contextual_onnx
    from ken.embedder.contextual_onnx import ContextEncoder, ContextModel
    from ken.model_assets import ModelAssets

    root, record = contextual_model
    model = ContextModel(ModelAssets.from_dict(record), 'find ', 'projection')
    monkeypatch.setattr(contextual_onnx, '_select_gpu_provider', lambda _pref: 'CUDAExecutionProvider')
    monkeypatch.setattr(contextual_onnx, '_probe_gpu_provider', lambda _prov: False)

    encoder = ContextEncoder(model, snapshot=root, device='auto')
    assert encoder.uses_gpu is False
    assert encoder.spec == model.spec
    assert encoder.providers == ('CPUExecutionProvider',)
    np.testing.assert_array_equal(encoder.embed_query('red')[:2], [3., 2.])


def test_fuse_nomic_bert_graph_skips_unrelated_models_and_falls_back(contextual_model, tmp_path):
    from ken.embedder.contextual_onnx import ContextEncoder, ContextModel, fuse_nomic_bert_graph
    from ken.model_assets import ModelAssets

    root, record = contextual_model
    assert fuse_nomic_bert_graph(root / 'onnx/model.onnx', tmp_path / 'skip.onnx') is False
    model = ContextModel(ModelAssets.from_dict(record), 'find ', 'projection', fused_cpu=True)
    encoder = ContextEncoder(model, snapshot=root)
    # Unsupported graph cleanly falls back to the raw CPU graph and updates spec.
    np.testing.assert_array_equal(encoder.embed_query('red')[:2], [3., 2.])
    assert encoder.model.fused_cpu is False
