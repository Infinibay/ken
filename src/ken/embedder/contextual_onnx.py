"""Pinned, lazy CPU/GPU contextual embeddings with verified raw-CLS policy."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from importlib import resources, import_module
from importlib.metadata import version
from pathlib import Path
from typing import Any

import numpy as np

from ken.model_assets import ModelAssets
from ken.retrieval.profile import EncoderSpec

logger = logging.getLogger("ken.embedder.contextual")

_GPU_PROVIDERS = (
    "CUDAExecutionProvider",
    "ROCMExecutionProvider",
)
_GPU_MAX_BATCH_SIZE = 32
_GPU_MAX_BATCH_TOKENS = 8192
_GPU_CACHE_VERSION = 3
_FUSED_CPU_CACHE_VERSION = 2


def _physical_cpu_count() -> int:
    """Estimate physical CPU cores so parallel inference does not oversubscribe cache."""
    cpu_root = Path("/sys/devices/system/cpu")
    if cpu_root.is_dir():
        cores: set[tuple[str, str]] = set()
        for entry in cpu_root.glob("cpu[0-9]*/topology"):
            try:
                core_id = (entry / "core_id").read_text().strip()
                pkg_id = (entry / "physical_package_id").read_text().strip()
            except OSError:
                continue
            if core_id and pkg_id:
                cores.add((pkg_id, core_id))
        if cores:
            return len(cores)
    logical = os.cpu_count() or 1
    return max(1, logical // 2) if logical >= 4 else logical


def passage_worker_count(count: int) -> int:
    """Bound concurrent batch-1 passage encodings to physical cores (or KEN_CONTEXT_WORKERS)."""
    if count <= 1:
        return max(1, count)
    override = os.environ.get("KEN_CONTEXT_WORKERS")
    if override:
        try:
            return min(count, max(1, int(override)))
        except ValueError:
            pass
    return min(count, _physical_cpu_count())


def _preload_ort_gpu_dlls(ort: Any) -> None:
    """Load bundled NVIDIA CUDA/cuDNN wheels into the process if available."""
    preload = getattr(ort, "preload_dlls", None)
    if callable(preload):
        try:
            preload()
        except Exception:
            pass


def _select_gpu_provider(pref: str) -> str | None:
    if pref == "cpu":
        return None
    try:
        ort = import_module("onnxruntime")
        _preload_ort_gpu_dlls(ort)
        available = set(ort.get_available_providers())
    except Exception:
        return None
    for provider in _GPU_PROVIDERS:
        if provider in available:
            return provider
    return None


def _gpu_device_ids(provider: str) -> list[int]:
    """Return GPU device IDs to use (explicit KEN_CONTEXT_DEVICE_ID or all local NVIDIA GPUs)."""
    raw = os.environ.get("KEN_CONTEXT_DEVICE_ID", "").strip()
    if raw:
        ids: list[int] = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                ids.append(int(part))
            except ValueError:
                logger.warning("ignoring invalid KEN_CONTEXT_DEVICE_ID=%r", raw)
                return [0]
        return ids or [0]
    if provider == "CUDAExecutionProvider":
        devs = sorted(
            int(p.name[len("nvidia"):])
            for p in Path("/dev").glob("nvidia[0-9]*")
            if p.name[len("nvidia"):].isdigit()
        )
        if devs:
            return devs
    return [0]


def _gpu_provider_options(provider: str, device_id: int | None = None) -> tuple[str, dict[str, Any]] | str:
    if device_id is not None:
        return (provider, {"device_id": device_id})
    raw = os.environ.get("KEN_CONTEXT_DEVICE_ID", "").strip()
    if raw:
        try:
            parsed = int(raw.split(",")[0].strip())
            return (provider, {"device_id": parsed})
        except ValueError:
            logger.warning("ignoring invalid KEN_CONTEXT_DEVICE_ID=%r", raw)
    return provider


def _probe_gpu_provider(provider: str) -> bool:
    """Verify the GPU execution provider initializes and executes FP32 MatMul."""
    try:
        ort = import_module("onnxruntime")
        onnx = import_module("onnx")
        helper, TensorProto = onnx.helper, onnx.TensorProto
        graph = helper.make_graph(
            [helper.make_node("MatMul", ["a", "b"], ["y"])],
            "gpu-probe",
            [
                helper.make_tensor_value_info("a", TensorProto.FLOAT, [1, 4]),
                helper.make_tensor_value_info("b", TensorProto.FLOAT, [4, 4]),
            ],
            [helper.make_tensor_value_info("y", TensorProto.FLOAT, [1, 4])],
        )
        model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 18)], ir_version=10)
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        session = ort.InferenceSession(
            model.SerializeToString(),
            sess_options=opts,
            providers=[_gpu_provider_options(provider), "CPUExecutionProvider"],
        )
        if provider not in session.get_providers():
            return False
        a = np.ones((1, 4), dtype=np.float32)
        b = np.eye(4, dtype=np.float32)
        out = session.run(["y"], {"a": a, "b": b})[0]
        return bool(np.allclose(out, a))
    except Exception as exc:
        logger.warning("GPU contextual provider %s unavailable (%s); falling back to CPU", provider, exc)
        return False


def dequantize_matmul_integer_graph(source: Path, destination: Path) -> bool:
    """Derive a GPU-friendly FP32 MatMul graph from a verified dynamic-INT8 ONNX file.

    Returns False when the graph has no ``MatMulInteger`` blocks or uses a fixed
    batch dimension of 1, leaving callers on the standard CPU path.
    """
    onnx = import_module("onnx")
    helper, numpy_helper = onnx.helper, onnx.numpy_helper

    model = onnx.load(str(source))
    # Require dynamic batch dimension so batched GPU execution is valid.
    for inp in model.graph.input:
        dims = inp.type.tensor_type.shape.dim
        if not dims or (dims[0].dim_value == 1 and not dims[0].dim_param):
            return False
    mmi_nodes = [n for n in model.graph.node if n.op_type == "MatMulInteger"]
    if not mmi_nodes:
        return False

    inits = {init.name: numpy_helper.to_array(init) for init in model.graph.initializer}
    nodes_by_out = {o: n for n in model.graph.node for o in n.output}
    consumers: dict[str, list[Any]] = {}
    for n in model.graph.node:
        for inp_name in n.input:
            consumers.setdefault(inp_name, []).append(n)

    to_remove: set[str] = set()
    new_nodes: dict[str, Any] = {}
    new_inits: list[Any] = []
    for n in mmi_nodes:
        x_q, w_q, _x_zp, w_zp = n.input
        dql = nodes_by_out.get(x_q)
        if dql is None or dql.op_type != "DynamicQuantizeLinear":
            return False
        cast_list = consumers.get(n.output[0], [])
        if len(cast_list) != 1 or cast_list[0].op_type != "Cast":
            return False
        cast_n = cast_list[0]
        mul_list = consumers.get(cast_n.output[0], [])
        if len(mul_list) != 1 or mul_list[0].op_type != "Mul":
            return False
        out_mul = mul_list[0]
        scale_in = [i for i in out_mul.input if i != cast_n.output[0]][0]
        scale_mul = nodes_by_out.get(scale_in)
        if scale_mul is None or scale_mul.op_type != "Mul":
            return False
        w_scale_name = [i for i in scale_mul.input if i != dql.output[1]][0]
        if w_q not in inits or w_zp not in inits or w_scale_name not in inits:
            return False
        w_fp32 = (
            (inits[w_q].astype(np.float32) - inits[w_zp].astype(np.float32))
            * inits[w_scale_name].astype(np.float32)
        ).astype(np.float32)
        w_name = n.name + "/dequant_weight"
        new_inits.append(numpy_helper.from_array(w_fp32, w_name))
        new_nodes[out_mul.name] = helper.make_node(
            "MatMul",
            [dql.input[0], w_name],
            list(out_mul.output),
            name=n.name + "/dequant_matmul",
        )
        to_remove.update([n.name, cast_n.name, scale_mul.name, out_mul.name, dql.name])

    rebuilt = [
        new_nodes[n.name] if n.name in new_nodes else n
        for n in model.graph.node
        if n.name in new_nodes or n.name not in to_remove
    ]
    del model.graph.node[:]
    model.graph.node.extend(rebuilt)
    used_inputs = {inp_name for n in model.graph.node for inp_name in n.input}
    kept_inits = [init for init in model.graph.initializer if init.name in used_inputs]
    del model.graph.initializer[:]
    model.graph.initializer.extend(kept_inits)
    model.graph.initializer.extend(new_inits)

    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".dequant-", suffix=".onnx", dir=destination.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        onnx.save(model, str(tmp_path))
        with tmp_path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        os.replace(tmp_path, destination)
        (destination.with_suffix(".sha256")).write_text(digest, encoding="utf-8")
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def _cached_gpu_graph(source: Path, source_sha256: str, *, fused: bool = True) -> Path | None:
    cache_root = Path(os.environ.get("KEN_CACHE_DIR", str(Path.home() / ".cache" / "ken"))).expanduser()
    tag = f"v{_GPU_CACHE_VERSION}-{source_sha256}" if fused else f"v{_GPU_CACHE_VERSION}-unfused-{source_sha256}"
    destination = cache_root / "models" / "context-gpu" / tag / "model.onnx"
    digest_path = destination.with_suffix(".sha256")
    if destination.is_file() and digest_path.is_file():
        expected = digest_path.read_text(encoding="utf-8").strip()
        with destination.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual == expected:
            return destination
    if fused:
        # Fuse RoPE + MultiHeadAttention (with batch Expand + key_padding_mask) first so
        # CUDA runs the 233-node fused Flash/Memory-Efficient Attention graph, then dequantize.
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_fused_name = tempfile.mkstemp(prefix=".fused-gpu-", suffix=".onnx", dir=destination.parent)
        os.close(fd)
        tmp_fused = Path(tmp_fused_name)
        try:
            if fuse_nomic_bert_graph(source, tmp_fused, batched=True):
                if dequantize_matmul_integer_graph(tmp_fused, destination):
                    return destination
        except Exception as exc:
            logger.warning("Fused GPU contextual graph build failed (%s); falling back to unfused dequant", exc)
        finally:
            tmp_fused.unlink(missing_ok=True)
            tmp_fused.with_suffix(".sha256").unlink(missing_ok=True)
    if not dequantize_matmul_integer_graph(source, destination):
        return None
    return destination


def fuse_nomic_bert_graph(source: Path, destination: Path, *, batched: bool = False) -> bool:
    """Fuse NomicBert RoPE + Attention into com.microsoft kernels and prune Layer-11 non-CLS tokens.

    Reduces the 3,827-node exported graph of CodeRankEmbed-onnx-int8 to 461 nodes (CPU INT8)
    or 233 nodes when combined with FP32 dequantization for batched GPU execution:
    - Shares one precomputed [512, 32] cos/sin RoPE table across all 12 layers.
    - Replaces ~180 unfused RoPE/Attention ops per layer with Split + RotaryEmbedding + MultiHeadAttention.
    - Slices Layer 11 Q and residual to token 0 (CLS) before Attention/FFN since sentence_embedding reads CLS only.
    - When ``batched=True``, expands position IDs to [batch, seq] and passes int32 key_padding_mask
      to MultiHeadAttention so padded batches remain bit-accurate (min_cos >= 0.999999).

    Returns False for graphs that do not match this exact architecture.
    """
    onnx = import_module("onnx")
    helper, numpy_helper, TensorProto = onnx.helper, onnx.numpy_helper, onnx.TensorProto

    model = onnx.load(str(source))
    nodes_by_name = {n.name: n for n in model.graph.node}
    nodes_by_out = {o: n for n in model.graph.node for o in n.output}
    inits = {i.name: numpy_helper.to_array(i) for i in model.graph.initializer}

    def get_const(name: str) -> np.ndarray | None:
        if name in inits:
            return inits[name]
        node = nodes_by_out.get(name)
        if node is None:
            return None
        for attr in node.attribute:
            if attr.name == "value":
                return numpy_helper.to_array(attr.t)
        return None

    # Verify all 12 NomicBert layers share the expected RoPE/Attention layout.
    num_layers = 12
    inv_freq0: np.ndarray | None = None
    scale_div0: float | None = None
    for i in range(num_layers):
        pfx = f"/0/auto_model/encoder/layers.{i}/attn"
        ein = nodes_by_name.get(f"{pfx}/rotary_emb/Einsum")
        div1 = nodes_by_name.get(f"{pfx}/Div_1")
        wqkv = nodes_by_name.get(f"{pfx}/Wqkv/MatMul_quant_output_scale_mul")
        resh1 = nodes_by_name.get(f"{pfx}/Reshape_1")
        if ein is None or div1 is None or wqkv is None or resh1 is None:
            return False
        inv_i = get_const(ein.input[1])
        div_i = get_const(div1.input[1])
        if inv_i is None or div_i is None or inv_i.shape != (32,):
            return False
        if inv_freq0 is None:
            inv_freq0 = inv_i.astype(np.float32)
            scale_div0 = float(div_i)
        elif not np.array_equal(inv_i.astype(np.float32), inv_freq0) or float(div_i) != scale_div0:
            return False
    if f"/0/auto_model/encoder/layers.{num_layers - 1}/Add" not in nodes_by_name:
        return False
    if inv_freq0 is None or scale_div0 is None or scale_div0 <= 0:
        return False

    positions = np.arange(512, dtype=np.float32)
    freqs = np.outer(positions, inv_freq0)
    cos_cache = np.cos(freqs).astype(np.float32)
    sin_cache = np.sin(freqs).astype(np.float32)

    if not any(op.domain == "com.microsoft" for op in model.opset_import):
        model.opset_import.append(helper.make_opsetid("com.microsoft", 1))

    keep_prefixes = tuple(
        p for i in range(num_layers) for p in (
            f"/0/auto_model/encoder/layers.{i}/attn/Wqkv/",
            f"/0/auto_model/encoder/layers.{i}/attn/out_proj/",
            f"/0/auto_model/encoder/layers.{i}/attn/Reshape_1_output_0_QuantizeLinear",
        )
    )
    attn_prefixes = tuple(f"/0/auto_model/encoder/layers.{i}/attn/" for i in range(num_layers))

    model.graph.initializer.extend([
        numpy_helper.from_array(cos_cache, "ken_rope/cos_cache"),
        numpy_helper.from_array(sin_cache, "ken_rope/sin_cache"),
        numpy_helper.from_array(np.array([768, 768, 768], dtype=np.int64), "ken_rope/qkv_splits"),
        numpy_helper.from_array(np.array([768, 768], dtype=np.int64), "ken_rope/kv_splits"),
        numpy_helper.from_array(np.array(0, dtype=np.int64), "ken_rope/zero"),
        numpy_helper.from_array(np.array(1, dtype=np.int64), "ken_rope/one"),
        numpy_helper.from_array(np.array([0], dtype=np.int64), "ken_rope/axis0"),
        numpy_helper.from_array(np.array([1], dtype=np.int64), "ken_rope/axis1"),
        numpy_helper.from_array(np.array(1, dtype=np.int64), "ken_rope/idx1"),
        numpy_helper.from_array(np.array([0], dtype=np.int64), "ken_rope/slice_s0"),
        numpy_helper.from_array(np.array([1], dtype=np.int64), "ken_rope/slice_e1"),
    ])

    last_layer = num_layers - 1
    # On CPU INT8 (not batched), split Layer-11 Wqkv into token-0-only Wq and all-token Wkv.
    # Verified bit-exact in docs/proofs/EmbedReductions.lean (`matmul_row0_slice_commutes`
    # and `rope_pos_zero_identity`: position-0 RoPE is the identity, cos(0)=1, sin(0)=0).
    l11_pfx = f"/0/auto_model/encoder/layers.{last_layer}/attn"
    l11_wqkv_split_names: set[str] = set()
    l11_wqkv_nodes: list[Any] = []
    if not batched:
        l11_mmi = nodes_by_name.get(f"{l11_pfx}/Wqkv/MatMul_quant")
        l11_sm = nodes_by_name.get(f"{l11_pfx}/Wqkv/MatMul_quant_scales_mul")
        l11_cast = nodes_by_name.get(f"{l11_pfx}/Wqkv/MatMul_output_0_output_quantized_cast")
        l11_om = nodes_by_name.get(f"{l11_pfx}/Wqkv/MatMul_quant_output_scale_mul")
        if (
            l11_mmi is not None
            and l11_sm is not None
            and l11_cast is not None
            and l11_om is not None
            and l11_mmi.input[1] in inits
            and l11_mmi.input[3] in inits
            and l11_sm.input[1] in inits
        ):
            w_qkv = inits[l11_mmi.input[1]]
            zp_qkv = inits[l11_mmi.input[3]]
            sc_qkv = inits[l11_sm.input[1]]
            if w_qkv.ndim == 2 and w_qkv.shape[1] == 2304:
                model.graph.initializer.extend([
                    numpy_helper.from_array(np.ascontiguousarray(w_qkv[:, :768]), "ken_rope/l11_wq"),
                    numpy_helper.from_array(np.ascontiguousarray(w_qkv[:, 768:]), "ken_rope/l11_wkv"),
                    numpy_helper.from_array(
                        zp_qkv if zp_qkv.ndim == 0 else np.ascontiguousarray(zp_qkv[:768]),
                        "ken_rope/l11_zpq",
                    ),
                    numpy_helper.from_array(
                        zp_qkv if zp_qkv.ndim == 0 else np.ascontiguousarray(zp_qkv[768:]),
                        "ken_rope/l11_zpkv",
                    ),
                    numpy_helper.from_array(
                        sc_qkv if sc_qkv.ndim == 0 else np.ascontiguousarray(sc_qkv[:768]),
                        "ken_rope/l11_scq",
                    ),
                    numpy_helper.from_array(
                        sc_qkv if sc_qkv.ndim == 0 else np.ascontiguousarray(sc_qkv[768:]),
                        "ken_rope/l11_sckv",
                    ),
                ])
                x_q_in, x_zp_in, x_sc_in = l11_mmi.input[0], l11_mmi.input[2], l11_sm.input[0]
                l11_wqkv_split_names = {l11_mmi.name, l11_sm.name, l11_cast.name, l11_om.name}
                l11_wqkv_nodes = [
                    helper.make_node(
                        "Slice",
                        [x_q_in, "ken_rope/slice_s0", "ken_rope/slice_e1", "ken_rope/axis1"],
                        ["ken_rope/l11_xq_cls"],
                        name="ken_rope/l11_xq_slice",
                    ),
                    helper.make_node(
                        "Mul", [x_sc_in, "ken_rope/l11_scq"], ["ken_rope/l11_q_s"], name="ken_rope/l11_q_smul"
                    ),
                    helper.make_node(
                        "MatMulInteger",
                        ["ken_rope/l11_xq_cls", "ken_rope/l11_wq", x_zp_in, "ken_rope/l11_zpq"],
                        ["ken_rope/l11_q_i32"],
                        name="ken_rope/l11_q_mmi",
                    ),
                    helper.make_node(
                        "Cast", ["ken_rope/l11_q_i32"], ["ken_rope/l11_q_f"], name="ken_rope/l11_q_cast",
                        to=TensorProto.FLOAT,
                    ),
                    helper.make_node(
                        "Mul", ["ken_rope/l11_q_f", "ken_rope/l11_q_s"], [f"{l11_pfx}/ken_q_cls"],
                        name="ken_rope/l11_q_omul",
                    ),
                    helper.make_node(
                        "Mul", [x_sc_in, "ken_rope/l11_sckv"], ["ken_rope/l11_kv_s"], name="ken_rope/l11_kv_smul"
                    ),
                    helper.make_node(
                        "MatMulInteger",
                        [x_q_in, "ken_rope/l11_wkv", x_zp_in, "ken_rope/l11_zpkv"],
                        ["ken_rope/l11_kv_i32"],
                        name="ken_rope/l11_kv_mmi",
                    ),
                    helper.make_node(
                        "Cast", ["ken_rope/l11_kv_i32"], ["ken_rope/l11_kv_f"], name="ken_rope/l11_kv_cast",
                        to=TensorProto.FLOAT,
                    ),
                    helper.make_node(
                        "Mul", ["ken_rope/l11_kv_f", "ken_rope/l11_kv_s"], ["ken_rope/l11_kv_out"],
                        name="ken_rope/l11_kv_omul",
                    ),
                    helper.make_node(
                        "Split",
                        ["ken_rope/l11_kv_out", "ken_rope/kv_splits"],
                        [f"{l11_pfx}/ken_k", f"{l11_pfx}/ken_v"],
                        name="ken_rope/l11_kv_split",
                        axis=-1,
                    ),
                ]

    new_nodes: list[Any] = [
        helper.make_node("Shape", ["input_ids"], ["ken_rope/in_shape"], name="ken_rope/Shape"),
        helper.make_node("Gather", ["ken_rope/in_shape", "ken_rope/idx1"], ["ken_rope/seq_len"], name="ken_rope/Gather", axis=0),
        helper.make_node("Range", ["ken_rope/zero", "ken_rope/seq_len", "ken_rope/one"], ["ken_rope/pos_1d"], name="ken_rope/Range"),
    ]
    if batched:
        new_nodes.extend([
            helper.make_node("Unsqueeze", ["ken_rope/pos_1d", "ken_rope/axis0"], ["ken_rope/pos_1xL"], name="ken_rope/Unsqueeze"),
            helper.make_node("Expand", ["ken_rope/pos_1xL", "ken_rope/in_shape"], ["ken_rope/pos_ids"], name="ken_rope/Expand"),
            helper.make_node("Cast", ["attention_mask"], ["ken_rope/mask_i32"], name="ken_rope/MaskCast", to=TensorProto.INT32),
        ])
    else:
        new_nodes.append(
            helper.make_node("Unsqueeze", ["ken_rope/pos_1d", "ken_rope/axis0"], ["ken_rope/pos_ids"], name="ken_rope/Unsqueeze")
        )
    inserted: set[int] = set()
    scale = float(1.0 / scale_div0)
    for n in model.graph.node:
        if n.name in l11_wqkv_split_names:
            continue
        if any(n.name.startswith(p) for p in attn_prefixes) and not any(n.name.startswith(k) for k in keep_prefixes):
            for i in range(num_layers):
                if n.name == f"/0/auto_model/encoder/layers.{i}/attn/Reshape_1" and i not in inserted:
                    inserted.add(i)
                    pfx = f"/0/auto_model/encoder/layers.{i}/attn"
                    if i == last_layer and l11_wqkv_nodes:
                        new_nodes.extend([
                            *l11_wqkv_nodes,
                            helper.make_node(
                                "RotaryEmbedding",
                                [f"{pfx}/ken_k", "ken_rope/pos_ids", "ken_rope/cos_cache", "ken_rope/sin_cache"],
                                [f"{pfx}/ken_k_rot"],
                                name=f"{pfx}/ken_rope_k",
                                domain="com.microsoft",
                                interleaved=0,
                                num_heads=12,
                                rotary_embedding_dim=64,
                            ),
                            helper.make_node(
                                "MultiHeadAttention",
                                [f"{pfx}/ken_q_cls", f"{pfx}/ken_k_rot", f"{pfx}/ken_v"],
                                [f"{pfx}/Reshape_1_output_0"],
                                name=f"{pfx}/ken_mha",
                                domain="com.microsoft",
                                num_heads=12,
                                scale=scale,
                            ),
                        ])
                        continue
                    if i == last_layer:
                        # Batched/GPU path: slice Q to token 0 directly and skip RoPE(Q) since
                        # position-0 RoPE is the exact identity (cos(0)=1, sin(0)=0).
                        new_nodes.extend([
                            helper.make_node(
                                "Split",
                                [f"{pfx}/Wqkv/MatMul_output_0", "ken_rope/qkv_splits"],
                                [f"{pfx}/ken_q", f"{pfx}/ken_k", f"{pfx}/ken_v"],
                                name=f"{pfx}/ken_split",
                                axis=-1,
                            ),
                            helper.make_node(
                                "Slice",
                                [f"{pfx}/ken_q", "ken_rope/slice_s0", "ken_rope/slice_e1", "ken_rope/axis1"],
                                [f"{pfx}/ken_q_cls"],
                                name=f"{pfx}/ken_q_cls_slice",
                            ),
                            helper.make_node(
                                "RotaryEmbedding",
                                [f"{pfx}/ken_k", "ken_rope/pos_ids", "ken_rope/cos_cache", "ken_rope/sin_cache"],
                                [f"{pfx}/ken_k_rot"],
                                name=f"{pfx}/ken_rope_k",
                                domain="com.microsoft",
                                interleaved=0,
                                num_heads=12,
                                rotary_embedding_dim=64,
                            ),
                            helper.make_node(
                                "MultiHeadAttention",
                                (
                                    [f"{pfx}/ken_q_cls", f"{pfx}/ken_k_rot", f"{pfx}/ken_v", "", "ken_rope/mask_i32"]
                                    if batched
                                    else [f"{pfx}/ken_q_cls", f"{pfx}/ken_k_rot", f"{pfx}/ken_v"]
                                ),
                                [f"{pfx}/Reshape_1_output_0"],
                                name=f"{pfx}/ken_mha",
                                domain="com.microsoft",
                                num_heads=12,
                                scale=scale,
                            ),
                        ])
                        continue
                    new_nodes.extend([
                        helper.make_node(
                            "Split",
                            [f"{pfx}/Wqkv/MatMul_output_0", "ken_rope/qkv_splits"],
                            [f"{pfx}/ken_q", f"{pfx}/ken_k", f"{pfx}/ken_v"],
                            name=f"{pfx}/ken_split",
                            axis=-1,
                        ),
                        helper.make_node(
                            "RotaryEmbedding",
                            [f"{pfx}/ken_q", "ken_rope/pos_ids", "ken_rope/cos_cache", "ken_rope/sin_cache"],
                            [f"{pfx}/ken_q_rot"],
                            name=f"{pfx}/ken_rope_q",
                            domain="com.microsoft",
                            interleaved=0,
                            num_heads=12,
                            rotary_embedding_dim=64,
                        ),
                        helper.make_node(
                            "RotaryEmbedding",
                            [f"{pfx}/ken_k", "ken_rope/pos_ids", "ken_rope/cos_cache", "ken_rope/sin_cache"],
                            [f"{pfx}/ken_k_rot"],
                            name=f"{pfx}/ken_rope_k",
                            domain="com.microsoft",
                            interleaved=0,
                            num_heads=12,
                            rotary_embedding_dim=64,
                        ),
                        helper.make_node(
                            "MultiHeadAttention",
                            (
                                [f"{pfx}/ken_q_rot", f"{pfx}/ken_k_rot", f"{pfx}/ken_v", "", "ken_rope/mask_i32"]
                                if batched
                                else [f"{pfx}/ken_q_rot", f"{pfx}/ken_k_rot", f"{pfx}/ken_v"]
                            ),
                            [f"{pfx}/Reshape_1_output_0"],
                            name=f"{pfx}/ken_mha",
                            domain="com.microsoft",
                            num_heads=12,
                            scale=scale,
                        ),
                    ])
            continue
        if n.name == f"/0/auto_model/encoder/layers.{last_layer}/Add":
            new_nodes.append(helper.make_node(
                "Slice",
                [n.input[1], "ken_rope/slice_s0", "ken_rope/slice_e1", "ken_rope/axis1"],
                ["ken_rope/l11_res_cls"],
                name="ken_rope/l11_res_slice",
            ))
            n = helper.make_node("Add", [n.input[0], "ken_rope/l11_res_cls"], list(n.output), name=n.name)
        new_nodes.append(n)

    prod = {o: n for n in new_nodes for o in n.output}
    alive: set[int] = set()
    stack = ["sentence_embedding"]
    while stack:
        tensor_name = stack.pop()
        node = prod.get(tensor_name)
        if node is not None and id(node) not in alive:
            alive.add(id(node))
            stack.extend(node.input)
    pruned = [n for n in new_nodes if id(n) in alive]
    del model.graph.node[:]
    model.graph.node.extend(pruned)
    used_inputs = {inp_name for n in model.graph.node for inp_name in n.input}
    kept_inits = [init for init in model.graph.initializer if init.name in used_inputs]
    del model.graph.initializer[:]
    model.graph.initializer.extend(kept_inits)
    del model.graph.output[:]
    model.graph.output.append(
        helper.make_tensor_value_info("sentence_embedding", TensorProto.FLOAT, ["batch_size", 768])
    )

    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".fused-", suffix=".onnx", dir=destination.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        onnx.save(model, str(tmp_path))
        with tmp_path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        os.replace(tmp_path, destination)
        destination.with_suffix(".sha256").write_text(digest, encoding="utf-8")
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def _cached_fused_cpu_graph(source: Path, source_sha256: str) -> Path | None:
    cache_root = Path(os.environ.get("KEN_CACHE_DIR", str(Path.home() / ".cache" / "ken"))).expanduser()
    destination = (
        cache_root / "models" / "context-fused" / f"v{_FUSED_CPU_CACHE_VERSION}-{source_sha256}" / "model.onnx"
    )
    digest_path = destination.with_suffix(".sha256")
    if destination.is_file() and digest_path.is_file():
        expected = digest_path.read_text(encoding="utf-8").strip()
        with destination.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual == expected:
            return destination
    if not fuse_nomic_bert_graph(source, destination):
        return None
    return destination


@dataclass(frozen=True)
class ContextModel:
    assets: ModelAssets
    query_prefix: str
    document_projection: str
    gpu: bool = False
    fused_cpu: bool = False

    def __post_init__(self) -> None:
        if {a.path for a in self.assets.artifacts} != {'onnx/model.onnx', 'tokenizer.json'}:
            raise ValueError('context model requires its graph and tokenizer')
        if not self.document_projection:
            raise ValueError('context model requires a source projection identity')

    @property
    def spec(self) -> EncoderSpec:
        # Preserve the measured identity, including tokenizer/runtime versions.
        if self.gpu:
            policy = 'GPU-dequant-FP32-raw-CLS-runtime-L2-prefix512-v1'
        elif self.fused_cpu:
            policy = 'CPU-fused-raw-CLS-runtime-L2-no-padding-prefix512-batch1-v2'
        else:
            policy = 'CPU-raw-CLS-runtime-L2-no-padding-prefix512-batch1-v1'
        identity = {'model_id': self.assets.model_id, 'upstream_revision': self.assets.revision,
            'artifacts': {a.path: a.sha256 for a in self.assets.artifacts},
            'query_prefix': self.query_prefix, 'document_projection': self.document_projection,
            'policy': policy,
            'runtime': {'numpy': np.__version__, 'onnxruntime': version('onnxruntime'),
                        'tokenizers': version('tokenizers')}}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        batch_size = _GPU_MAX_BATCH_SIZE if self.gpu else 1
        return EncoderSpec(self.assets.model_id, digest, 'provided', sequence_length=512, batch_size=batch_size)


class ContextEncoder:
    """Return raw model vectors; contextual retrieval owns explicit L2 scoring."""

    def __init__(self, model: ContextModel, *, snapshot: Path | None = None,
                 cache_dir: Path | None = None, local_files_only: bool = False,
                 device: str | None = None) -> None:
        pref = (device or os.environ.get("KEN_CONTEXT_DEVICE", "auto")).strip().lower()
        # Keep explicit local snapshot fixtures on CPU unless GPU is requested explicitly.
        effective_pref = "cpu" if (snapshot is not None and device is None) else (
            "gpu" if pref in {"gpu", "cuda"} else ("cpu" if pref == "cpu" else "auto")
        )
        gpu_provider = _select_gpu_provider(effective_pref)
        if gpu_provider is not None and not _probe_gpu_provider(gpu_provider):
            gpu_provider = None
        self._gpu_provider: str | None = gpu_provider
        self.model = replace(model, gpu=gpu_provider is not None) if model.gpu != (gpu_provider is not None) else model
        self.spec = self.model.spec
        self._snapshot, self._cache_dir = snapshot, cache_dir
        self._local_files_only = local_files_only
        self._session: Any = None
        self._extra_gpu_sessions: list[Any] = []
        self._tokenizer: Any = None
        self._pad_id: int = 0
        self._lock = threading.Lock()
        self._cpu_pool: ThreadPoolExecutor | None = None
        self._cpu_pool_workers: int = 0

    def _get_cpu_pool(self, workers: int) -> ThreadPoolExecutor:
        if self._cpu_pool is not None and self._cpu_pool_workers == workers:
            return self._cpu_pool
        with self._lock:
            if self._cpu_pool is not None and self._cpu_pool_workers == workers:
                return self._cpu_pool
            if self._cpu_pool is not None:
                self._cpu_pool.shutdown(wait=False)
            self._cpu_pool = ThreadPoolExecutor(max_workers=workers)
            self._cpu_pool_workers = workers
            return self._cpu_pool

    def __del__(self) -> None:
        pool = getattr(self, "_cpu_pool", None)
        if pool is not None:
            try:
                pool.shutdown(wait=False)
            except Exception:
                pass

    @property
    def uses_gpu(self) -> bool:
        return self._gpu_provider is not None

    def _load_cpu_session(self, ort: Any, model_path: Path, *, cache_tag: str | None = None) -> Any:
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        # Disable intra-op busy spinning so concurrent batch-1 passage
        # encodings share physical cores without stealing cycles.
        options.add_session_config_entry('session.intra_op.allow_spinning', '0')
        options.add_session_config_entry('session.set_denormal_as_zero', '1')
        load_path = model_path
        if cache_tag:
            cache_root = Path(os.environ.get("KEN_CACHE_DIR", str(Path.home() / ".cache" / "ken"))).expanduser()
            opt_dir = cache_root / "models" / "context-ort-opt"
            opt_path = opt_dir / f"{cache_tag}-ort{version('onnxruntime')}.onnx"
            if opt_path.is_file() and opt_path.stat().st_size > 0:
                load_path = opt_path
            else:
                try:
                    opt_dir.mkdir(parents=True, exist_ok=True)
                    options.optimized_model_filepath = str(opt_path)
                except OSError:
                    pass
        try:
            session = ort.InferenceSession(str(load_path), sess_options=options,
                                           providers=['CPUExecutionProvider'])
        except Exception:
            if load_path != model_path:
                load_path.unlink(missing_ok=True)
                options = ort.SessionOptions()
                options.intra_op_num_threads = 2
                options.inter_op_num_threads = 1
                options.add_session_config_entry('session.intra_op.allow_spinning', '0')
                session = ort.InferenceSession(str(model_path), sess_options=options,
                                               providers=['CPUExecutionProvider'])
            else:
                raise
        if session.get_providers() != ['CPUExecutionProvider']:
            raise ValueError('CPU contextual provider required')
        return session

    def _load(self) -> None:
        if self._session is not None:
            return
        with self._lock:
            if self._session is not None:
                return
            ort = import_module("onnxruntime")
            Tokenizer = import_module("tokenizers").Tokenizer
            root = (self.model.assets.verify(self._snapshot) if self._snapshot is not None
                    else self.model.assets.resolve(cache_dir=self._cache_dir,
                                                   local_files_only=self._local_files_only))
            model_path = root / 'onnx/model.onnx'
            tokenizer = Tokenizer.from_file(str(root / 'tokenizer.json'))
            tokenizer.no_padding()
            tokenizer.enable_truncation(max_length=512)
            pad_id = tokenizer.token_to_id("[PAD]")
            if pad_id is None:
                pad_id = tokenizer.token_to_id("<pad>")
            self._pad_id = int(pad_id) if pad_id is not None else 0

            session = None
            extra_gpu_sessions: list[Any] = []
            if self._gpu_provider is not None:
                _preload_ort_gpu_dlls(ort)
                source_sha = next(a.sha256 for a in self.model.assets.artifacts if a.path == 'onnx/model.onnx')
                device_ids = _gpu_device_ids(self._gpu_provider)
                probe_feed = {
                    'input_ids': np.array([[101, 102]], dtype=np.int64),
                    'attention_mask': np.array([[1, 1]], dtype=np.int64),
                }
                for try_fused in (True, False):
                    try:
                        gpu_graph = _cached_gpu_graph(model_path, source_sha, fused=try_fused)
                        if gpu_graph is None:
                            continue
                        opts = ort.SessionOptions()
                        opts.intra_op_num_threads = 2
                        opts.inter_op_num_threads = 1
                        candidate = ort.InferenceSession(
                            str(gpu_graph),
                            sess_options=opts,
                            providers=[_gpu_provider_options(self._gpu_provider, device_ids[0]), 'CPUExecutionProvider'],
                        )
                        if self._gpu_provider not in candidate.get_providers():
                            continue
                        # Verify end-to-end GPU kernel execution (e.g. MultiHeadAttention requires cuDNN;
                        # if cuDNN is absent, fall back cleanly to the cuBLAS-only unfused GPU graph).
                        candidate.run(['sentence_embedding'], probe_feed)
                        session = candidate
                        for dev_id in device_ids[1:]:
                            try:
                                extra_opts = ort.SessionOptions()
                                extra_opts.intra_op_num_threads = 2
                                extra_opts.inter_op_num_threads = 1
                                extra = ort.InferenceSession(
                                    str(gpu_graph),
                                    sess_options=extra_opts,
                                    providers=[_gpu_provider_options(self._gpu_provider, dev_id), 'CPUExecutionProvider'],
                                )
                                if self._gpu_provider in extra.get_providers():
                                    extra.run(['sentence_embedding'], probe_feed)
                                    extra_gpu_sessions.append(extra)
                            except Exception:
                                pass
                        break
                    except Exception as exc:
                        logger.warning(
                            "GPU contextual session (fused=%s) failed (%s)",
                            try_fused,
                            exc,
                        )
                if session is None:
                    logger.warning("GPU contextual session unavailable; falling back to CPU")
                    self._gpu_provider = None
                    self.model = replace(self.model, gpu=False)
                    self.spec = self.model.spec

            if session is None:
                cpu_graph = model_path
                source_sha = next(
                    a.sha256 for a in self.model.assets.artifacts if a.path == 'onnx/model.onnx'
                )
                if self.model.fused_cpu:
                    try:
                        fused = _cached_fused_cpu_graph(model_path, source_sha)
                        if fused is not None:
                            cpu_graph = fused
                    except Exception as exc:
                        logger.warning("Fused CPU contextual graph unavailable (%s); using raw graph", exc)
                if cpu_graph != model_path:
                    try:
                        session = self._load_cpu_session(
                            ort, cpu_graph, cache_tag=f"fused-v{_FUSED_CPU_CACHE_VERSION}-{source_sha[:16]}"
                        )
                    except Exception as exc:
                        logger.warning("Fused CPU contextual session failed (%s); falling back to raw graph", exc)
                        session = None
                if session is None:
                    if self.model.fused_cpu:
                        self.model = replace(self.model, fused_cpu=False)
                        self.spec = self.model.spec
                    session = self._load_cpu_session(ort, model_path)
            self._tokenizer, self._session = tokenizer, session
            self._extra_gpu_sessions = extra_gpu_sessions

    @property
    def providers(self) -> tuple[str, ...]:
        self._load()
        return tuple(self._session.get_providers())

    def _run_tokens(self, ids: list[int], attention_mask: list[int]) -> np.ndarray:
        inputs = {'input_ids': np.array([ids], dtype=np.int64),
                  'attention_mask': np.array([attention_mask], dtype=np.int64)}
        vector = self._session.run(['sentence_embedding'], inputs)[0][0]
        if vector.shape != (768,) or vector.dtype != np.float32 or not np.isfinite(vector).all():
            raise ValueError('invalid contextual embedding')
        return vector

    def _run_token_batch(
        self,
        batch: list[tuple[list[int], list[int]]],
        *,
        session: Any | None = None,
    ) -> list[np.ndarray]:
        max_len = max(len(ids) for ids, _ in batch)
        count = len(batch)
        input_ids = np.full((count, max_len), self._pad_id, dtype=np.int64)
        attention_mask = np.zeros((count, max_len), dtype=np.int64)
        for row, (ids, mask) in enumerate(batch):
            length = len(ids)
            input_ids[row, :length] = ids
            attention_mask[row, :length] = mask
        active_session = session if session is not None else self._session
        vectors = active_session.run(
            ['sentence_embedding'],
            {'input_ids': input_ids, 'attention_mask': attention_mask},
        )[0]
        if vectors.shape != (count, 768) or vectors.dtype != np.float32 or not np.isfinite(vectors).all():
            raise ValueError('invalid contextual embedding')
        return [vectors[row] for row in range(count)]

    def _encode(self, text: str) -> np.ndarray:
        self._load()
        tokens = self._tokenizer.encode(text)
        return self._run_tokens(tokens.ids, tokens.attention_mask)

    def embed_query(self, query: str) -> np.ndarray:
        return self._encode(self.model.query_prefix + query)

    def embed_passages(self, texts: list[str]) -> list[np.ndarray]:
        if not texts:
            return []
        if len(texts) == 1:
            return [self._encode(texts[0])]
        self._load()
        encode_fast = getattr(self._tokenizer, "encode_batch_fast", None)
        encodings = encode_fast(texts) if encode_fast is not None else self._tokenizer.encode_batch(texts)
        unique_tokens: list[tuple[list[int], list[int]]] = []
        seen: dict[tuple[tuple[int, ...], tuple[int, ...]], int] = {}
        slots: list[int] = []
        for enc in encodings:
            key = (tuple(enc.ids), tuple(enc.attention_mask))
            slot = seen.get(key)
            if slot is None:
                slot = len(unique_tokens)
                seen[key] = slot
                unique_tokens.append((enc.ids, enc.attention_mask))
            slots.append(slot)
        # Schedule longest sequences first (LPT) to avoid tail stragglers on CPU
        # and minimize padding waste in length-sorted batches on GPU.
        order = sorted(range(len(unique_tokens)), key=lambda i: len(unique_tokens[i][0]), reverse=True)
        unique_vectors: list[np.ndarray | None] = [None] * len(unique_tokens)

        if self._gpu_provider is not None:
            gpu_batches: list[list[int]] = []
            cursor = 0
            total = len(order)
            while cursor < total:
                max_len = max(1, len(unique_tokens[order[cursor]][0]))
                limit = max(1, min(_GPU_MAX_BATCH_SIZE, _GPU_MAX_BATCH_TOKENS // max_len))
                gpu_batches.append(order[cursor:cursor + limit])
                cursor += limit
            gpu_sessions = [self._session, *self._extra_gpu_sessions]
            if len(gpu_sessions) > 1 and len(gpu_batches) >= 2:
                gpu_queue: queue.SimpleQueue[list[int]] = queue.SimpleQueue()
                for batch_indices in gpu_batches:
                    gpu_queue.put(batch_indices)

                def run_gpu_worker(gpu_sess: Any) -> None:
                    while True:
                        try:
                            batch_indices = gpu_queue.get_nowait()
                        except queue.Empty:
                            return
                        batch_vecs = self._run_token_batch(
                            [unique_tokens[i] for i in batch_indices],
                            session=gpu_sess,
                        )
                        for idx, vec in zip(batch_indices, batch_vecs, strict=True):
                            unique_vectors[idx] = vec

                with ThreadPoolExecutor(max_workers=len(gpu_sessions)) as pool:
                    futures = [pool.submit(run_gpu_worker, sess) for sess in gpu_sessions]
                    for future in futures:
                        future.result()
            else:
                for batch_indices in gpu_batches:
                    batch_vecs = self._run_token_batch([unique_tokens[i] for i in batch_indices])
                    for idx, vec in zip(batch_indices, batch_vecs, strict=True):
                        unique_vectors[idx] = vec
        else:
            workers = passage_worker_count(len(order))
            if workers <= 1:
                for idx in order:
                    ids, mask = unique_tokens[idx]
                    unique_vectors[idx] = self._run_tokens(ids, mask)
            else:
                work: queue.SimpleQueue[int] = queue.SimpleQueue()
                for idx in order:
                    work.put(idx)

                def run_worker() -> None:
                    while True:
                        try:
                            idx = work.get_nowait()
                        except queue.Empty:
                            return
                        ids, mask = unique_tokens[idx]
                        unique_vectors[idx] = self._run_tokens(ids, mask)

                pool = self._get_cpu_pool(workers)
                futures = [pool.submit(run_worker) for _ in range(workers)]
                for future in futures:
                    future.result()

        out: list[np.ndarray] = []
        used: set[int] = set()
        for slot in slots:
            slot_vec = unique_vectors[slot]
            assert slot_vec is not None
            if slot in used:
                out.append(slot_vec.copy())
            else:
                used.add(slot)
                out.append(slot_vec)
        return out


def code_context_model() -> ContextModel:
    data = json.loads(resources.files('ken.embedder').joinpath('data/code-context-int8.json').read_text())
    return ContextModel(
        ModelAssets.from_dict(data),
        data['query_prefix'],
        data['document_projection'],
        fused_cpu=True,
    )
