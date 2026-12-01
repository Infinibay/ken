"""Pinned Model2Vec pooling shared by production and experimental controls."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, cast

import numpy as np

from ken.model_assets import ModelAssets
from ken.retrieval.profile import EncoderSpec


_TERM_CACHE_BYTES = 8 * 1024 * 1024
_TERM_CACHE_ENTRIES = 8192
_TERM_CACHE_OVERHEAD = 256


def _detect_newline_compositional(tokenizer: Any) -> bool:
    """True when the tokenizer splits on whitespace before independent WordPiece encoding.

    By ``whitespace_pretok_append`` (``docs/proofs/EmbedReductions.lean``), such a
    tokenizer is a monoid homomorphism across ``\\n`` boundaries.
    """
    to_str = getattr(tokenizer, "to_str", None)
    if not callable(to_str):
        return False
    try:
        cfg = json.loads(to_str())
    except Exception:
        return False
    model_type = (cfg.get("model") or {}).get("type")
    pretok_type = (cfg.get("pre_tokenizer") or {}).get("type")
    if model_type not in ("WordPiece", "WordLevel"):
        return False
    return pretok_type in ("BertPreTokenizer", "Whitespace", "WhitespaceSplit")


def _pool_worker_count(n_batches: int) -> int:
    if n_batches <= 1:
        return 1
    return min(n_batches, 16, max(1, (os.cpu_count() or 1) // 2))


def _cacheable_term(text: str) -> bool:
    return bool(text) and len(text) <= 128 and not any(char.isspace() for char in text)


def _term_size(text: str, vector: np.ndarray) -> int:
    return vector.nbytes + len(text.encode('utf-8')) + _TERM_CACHE_OVERHEAD


class RegisteredStaticEncoder:
    """Bind local weights, tokenizer, runtime and pooling to one immutable profile."""

    def __init__(self, snapshot: Path, registration: Mapping[str, Any], *,
                 loader: Callable[..., Any] | None = None) -> None:
        if not snapshot.is_dir() or snapshot.name != registration['revision']:
            raise ValueError('registered static model revision required')
        artifacts = {name: dict(expected) for name, expected in registration['artifacts'].items()}
        if not any(name.endswith('.safetensors') for name in artifacts):
            raise ValueError('registered static weights required')
        if not any(name.endswith('tokenizer.json') for name in artifacts):
            raise ValueError('registered tokenizer artifact required')
        ModelAssets.from_dict(registration).verify(snapshot)
        if loader is None:
            loader = import_module('model2vec').StaticModel.from_pretrained
        self.model = loader(snapshot, normalize=True, force_download=False)
        # Native mean pooling consumes every returned token id, including PAD.
        # Tokenizer-wide truncation would also hide overflow from token_count.
        self.model.tokenizer.no_padding()
        self.model.tokenizer.no_truncation()
        dtype = str(self.model.embedding.dtype)
        if dtype not in ('float16', 'float32'):
            raise ValueError('control requires native float16 or float32 static weights')
        self.identity = {
            'model_id': registration['model_id'], 'hf_revision': registration['revision'],
            'artifacts': artifacts, 'dtype': dtype, 'dimension': int(self.model.embedding.shape[1]),
            'runtime': {p: version(p) for p in ('numpy', 'model2vec', 'tokenizers', 'safetensors')},
            'pooling': 'model2vec-native-mean-L2-v1', 'sequence_length': 512,
            'tokenizer_policy': 'no-padding-no-hidden-truncation-v1',
            'multiprocessing': False, 'batch_size': 1024, 'device': 'cpu',
        }
        revision = hashlib.sha256(json.dumps(self.identity, sort_keys=True).encode()).hexdigest()
        self.spec = EncoderSpec(registration['model_id'], revision, 'provided', dtype=dtype)
        self._term_vectors: OrderedDict[str, np.ndarray] = OrderedDict()
        self._term_bytes = 0
        self._term_lock = threading.Lock()
        self.is_newline_compositional = _detect_newline_compositional(self.model.tokenizer)
        self._emb_f32: np.ndarray | None = None
        self._pad_id: int = -1
        self._unk_id: int | None = getattr(self.model, "unk_token_id", None)
        self._median_token_length: int = int(getattr(self.model, "median_token_length", 7) or 7)
        if (
            getattr(self.model, "token_mapping", None) is None
            and getattr(self.model, "weights", None) is None
            and bool(getattr(self.model, "normalize", False))
        ):
            # Materialize a contiguous float32 lookup table with zeroed UNK and PAD rows.
            # By `zero_row_annihilation` + `l2_direction_scale_invariant`
            # (docs/proofs/EmbedReductions.lean), summing float32 rows and L2-normalizing
            # avoids NumPy's scalar float16 reduction and Python-loop UNK filtering.
            vocab_size, dim = self.model.embedding.shape
            emb_f32 = np.empty((vocab_size + 1, dim), dtype=np.float32)
            emb_f32[:vocab_size] = self.model.embedding
            if self._unk_id is not None and 0 <= self._unk_id < vocab_size:
                emb_f32[self._unk_id] = 0.0
            emb_f32[vocab_size] = 0.0
            self._emb_f32 = emb_f32
            self._pad_id = vocab_size
            self._native_encode = self.model.encode
            self.model.encode = self._fast_encode

    def encode_fast_encodings(self, texts: Sequence[str]) -> list[Any]:
        """Run fast Rust batch tokenization without offset tracking."""
        if not texts:
            return []
        encode_fast = getattr(self.model.tokenizer, "encode_batch_fast", None)
        if encode_fast is not None:
            return encode_fast(list(texts), add_special_tokens=False)
        encode_batch = getattr(self.model.tokenizer, "encode_batch", None)
        if encode_batch is not None:
            return encode_batch(list(texts), add_special_tokens=False)
        return self.model.tokenize(list(texts), max_length=None)

    def pool_encodings_unnormalized(
        self,
        encodings: Sequence[Any],
        *,
        max_length: int | None = 512,
    ) -> np.ndarray:
        """Sum-pool pre-tokenized encodings into an unnormalized ``(N, dim)`` float32 matrix.

        Requires ``self._emb_f32`` to be initialized. Lengths are read directly via
        ``len(encoding)`` and sequences are sorted into small L3-resident mini-batches
        padded with ``self._pad_id`` (whose row is identically zero).
        """
        emb_f32 = self._emb_f32
        if emb_f32 is None:
            raise RuntimeError("fast float32 table unavailable for this static model")
        n = len(encodings)
        dim = emb_f32.shape[1]
        if n == 0:
            return np.zeros((0, dim), dtype=np.float32)
        pad_id = self._pad_id
        unk_id = self._unk_id
        lens = [len(e) for e in encodings]
        sums = np.zeros((n, dim), dtype=np.float32)

        def _extract_ids(enc: Any, length: int) -> list[int]:
            ids = enc.ids
            if max_length is not None and length > max_length:
                if unk_id is not None:
                    ids = [tid for tid in ids if tid != unk_id]
                return ids[:max_length]
            return ids

        if n <= 64:
            for row, (enc, length) in enumerate(zip(encodings, lens, strict=True)):
                if length:
                    ids = _extract_ids(enc, length)
                    if ids:
                        sums[row] = emb_f32[ids].sum(axis=0)
            return sums

        order = sorted(range(n), key=lens.__getitem__)
        batches = [order[start : start + 64] for start in range(0, n, 64)]

        def _pool_batch(idxs: list[int]) -> None:
            raw_max = lens[idxs[-1]]
            if raw_max == 0:
                return
            max_l = min(max_length, raw_max) if max_length is not None else raw_max
            ids_2d = np.full((len(idxs), max_l), pad_id, dtype=np.int32)
            for row, i in enumerate(idxs):
                length = lens[i]
                if not length:
                    continue
                ids = _extract_ids(encodings[i], length)
                actual = len(ids)
                if actual:
                    ids_2d[row, :actual] = ids
            sums[idxs] = emb_f32[ids_2d].sum(axis=1)

        workers = _pool_worker_count(len(batches))
        if workers <= 1:
            for batch in batches:
                _pool_batch(batch)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(_pool_batch, batches))
        return sums

    @staticmethod
    def normalize_sums(sums: np.ndarray) -> np.ndarray:
        """L2-normalize unnormalized sum vectors in-place, preserving zero vectors."""
        if not sums.size:
            return sums
        norms = np.linalg.norm(sums, axis=1, keepdims=True)
        np.maximum(norms, 1e-32, out=norms)
        sums /= norms
        return sums

    def _fast_encode(
        self,
        sentences: Sequence[str] | str,
        show_progress_bar: bool = False,
        max_length: int | None = 512,
        batch_size: int = 1024,
        use_multiprocessing: bool = False,
        **kwargs: Any,
    ) -> np.ndarray:
        if isinstance(sentences, str):
            return self._fast_encode([sentences], max_length=max_length)[0]
        if not sentences:
            return np.zeros((0, self.dim), dtype=np.float32)
        if max_length is not None:
            char_cap = max_length * self._median_token_length
            trimmed = [s[:char_cap] if len(s) > char_cap else s for s in sentences]
        else:
            trimmed = list(sentences)
        encodings = self.encode_fast_encodings(trimmed)
        sums = self.pool_encodings_unnormalized(encodings, max_length=max_length)
        return self.normalize_sums(sums)

    def token_count(self, text: str) -> int:
        encode = getattr(self.model.tokenizer, "encode", None)
        if encode is not None:
            return len(encode(text, add_special_tokens=False))
        return len(self.model.tokenize([text], max_length=None)[0])

    def token_counts(self, texts: list[str]) -> list[int]:
        if not texts:
            return []
        encode_fast = getattr(self.model.tokenizer, "encode_batch_fast", None)
        if encode_fast is not None:
            return [len(encoding) for encoding in encode_fast(texts, add_special_tokens=False)]
        encode_batch = getattr(self.model.tokenizer, "encode_batch", None)
        if encode_batch is not None:
            return [len(encoding) for encoding in encode_batch(texts, add_special_tokens=False)]
        return [len(ids) for ids in self.model.tokenize(texts, max_length=None)]

    def token_offsets(self, texts: list[str]) -> list[list[tuple[int, int]]]:
        if not texts:
            return []
        encode_batch = getattr(self.model.tokenizer, "encode_batch", None)
        if encode_batch is None:
            raise AttributeError("tokenizer does not expose encode_batch")
        return [
            encoding.offsets
            for encoding in encode_batch(texts, add_special_tokens=False)
        ]

    def embed_passages(self, texts: list[str]) -> list[np.ndarray]:
        if not texts:
            return []
        # The registered pooling is text-independent. Cache only short lexical
        # inputs; source passages and sentences must not accumulate here.
        result: list[np.ndarray | None] = [None] * len(texts)
        missing: list[int] = []
        with self._term_lock:
            for i, text in enumerate(texts):
                cached = self._term_vectors.get(text) if _cacheable_term(text) else None
                if cached is None:
                    missing.append(i)
                else:
                    self._term_vectors.move_to_end(text)
                    result[i] = cached.copy()
        if missing:
            vectors = self.model.encode([texts[i] for i in missing],
                max_length=self.spec.sequence_length, use_multiprocessing=False, batch_size=1024)
            with self._term_lock:
                for i, vector in zip(missing, vectors, strict=True):
                    value = np.asarray(vector, dtype=np.float32)
                    result[i] = value
                    text = texts[i]
                    if not _cacheable_term(text):
                        continue
                    size = _term_size(text, value)
                    if size > _TERM_CACHE_BYTES or _TERM_CACHE_ENTRIES < 1:
                        continue
                    previous = self._term_vectors.pop(text, None)
                    if previous is not None:
                        self._term_bytes -= _term_size(text, previous)
                    stored = value.copy()
                    stored.setflags(write=False)
                    self._term_vectors[text] = stored
                    self._term_bytes += size
                    while self._term_bytes > _TERM_CACHE_BYTES or len(self._term_vectors) > _TERM_CACHE_ENTRIES:
                        key, evicted = self._term_vectors.popitem(last=False)
                        self._term_bytes -= _term_size(key, evicted)
        return cast(list[np.ndarray], result)

    def embed_query(self, text: str) -> np.ndarray:
        return self.embed_passages([text])[0]


    @property
    def dim(self) -> int:
        return int(self.model.embedding.shape[1])

    def embed_queries(self, texts: list[str]) -> list[np.ndarray]:
        return self.embed_passages(texts)


class Model2VecEmbedder:
    """Lazy static lookup over verified public model data; no transformer runtime."""

    def __init__(self, assets: ModelAssets, *, cache_dir: Path | None = None,
                 local_files_only: bool = False) -> None:
        self.assets = assets
        self._cache_dir = cache_dir
        self._local_files_only = local_files_only
        self._encoder: RegisteredStaticEncoder | None = None
        self._lock = threading.Lock()

    def _load(self) -> RegisteredStaticEncoder:
        if self._encoder is None:
            with self._lock:
                if self._encoder is None:
                    snapshot = self.assets.resolve(cache_dir=self._cache_dir, local_files_only=self._local_files_only)
                    self._encoder = RegisteredStaticEncoder(snapshot, self.assets.to_dict())
        return self._encoder

    @property
    def registered(self) -> RegisteredStaticEncoder:
        """Verified pooling/runtime identity for the source-feature rankers."""
        return self._load()

    @property
    def is_newline_compositional(self) -> bool:
        return self._load().is_newline_compositional

    @property
    def dim(self) -> int:
        return self._load().dim

    def token_count(self, text: str) -> int:
        return self._load().token_count(text)

    def token_counts(self, texts: list[str]) -> list[int]:
        return self._load().token_counts(texts) if texts else []

    def token_offsets(self, texts: list[str]) -> list[list[tuple[int, int]]]:
        return self._load().token_offsets(texts) if texts else []

    def embed_passages(self, texts: list[str]) -> list[np.ndarray]:
        return self._load().embed_passages(texts) if texts else []

    def embed_queries(self, texts: list[str]) -> list[np.ndarray]:
        return self.embed_passages(texts)

    def embed_query(self, text: str) -> np.ndarray:
        return self.embed_passages([text])[0]


def potion_assets() -> ModelAssets:
    """The exact winning static control, with portable upstream artifact pins."""
    artifact = resources.files('ken.embedder').joinpath('data/potion-code-16M-v2.json')
    return ModelAssets.from_dict(json.loads(artifact.read_text()))
