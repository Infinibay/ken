"""Prepare generation-bound contextual source views from a reusable vector cache."""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np

from ken.embedder.contextual_onnx import ContextEncoder, passage_worker_count
from ken.model_assets import ModelPreparationError
from ken.retrieval.contextual import ContextualRetriever, OwnerVectorSnapshot
from ken.retrieval.description import OwnerDescription, owner_text_fields
from ken.retrieval.model import EntityKey
from ken.retrieval.piece_catalog import SourceCatalog
from ken.retrieval.profile import EncoderSpec
from ken.retrieval.source_views import (
    LazySourceViewSnapshot,
    SOURCE_VIEW_NAMES,
    SOURCE_VIEW_PROJECTION,
    SourceViewProvider,
    SourceViewSnapshot,
    owner_view_texts_from_fields,
)


_CACHE_BATCH = 32
_CACHE_READ_BATCH = 500


def _sha(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _valid(vector: np.ndarray) -> np.ndarray:
    value = np.asarray(vector, dtype=np.float32)
    if (value.shape != (768,) or not np.isfinite(value).all()
            or not np.isclose(np.linalg.norm(value), 1., rtol=1e-5, atol=1e-5)):
        raise ValueError('context cache requires a normalized finite vector')
    return value


def _normalize_raw(vector: np.ndarray) -> np.ndarray:
    raw = np.asarray(vector, dtype=np.float32)
    norm = np.linalg.norm(raw)
    if not np.isfinite(norm) or norm <= 1e-9:
        raise ValueError('invalid contextual source norm')
    return _valid((raw / norm).astype(np.float32))


def full_owner_text_from_fields(path: str, fields: dict[str, str]) -> str:
    return '\n'.join([path, fields['identity'], fields['signature'],
        'Documentation: '+fields['documentation'][:800], 'Source:', fields['implementation']])


def full_owner_text(description: OwnerDescription) -> str:
    return full_owner_text_from_fields(description.entity.path, description.fields)


class ContextVectorCache:
    """Persist normalized source vectors by exact text and immutable model policy."""
    def __init__(self, directory: Path, model: EncoderSpec):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.directory/'vectors.db', timeout=60)
        self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('PRAGMA synchronous=NORMAL')
        self.model = model.key
        self.conn.execute('CREATE TABLE IF NOT EXISTS vectors('
            'model TEXT, hash TEXT, text TEXT, vector BLOB, PRIMARY KEY(model,hash))')

    def __enter__(self) -> ContextVectorCache:
        return self

    def __exit__(self, *args: Any) -> None:
        self.conn.close()

    def get(self, text: str) -> np.ndarray | None:
        digest = hashlib.sha256(text.encode()).hexdigest()
        row = self.conn.execute('SELECT text,vector FROM vectors WHERE model=? AND hash=?',
                                (self.model, digest)).fetchone()
        if row is None:
            return None
        if row[0] != text:
            raise ValueError('context cache text identity mismatch')
        return _valid(np.frombuffer(row[1], dtype=np.float32))

    def put(self, text: str, vector: np.ndarray) -> None:
        self.put_many(((text, vector),))

    def get_many(self, texts: list[str]) -> dict[str, np.ndarray]:
        """Look up exact-text vectors in bounded SQLite parameter batches."""
        if not texts:
            return {}
        expected = {hashlib.sha256(text.encode()).hexdigest(): text for text in texts}
        hashes = list(expected)
        values: dict[str, np.ndarray] = {}
        for start in range(0, len(hashes), _CACHE_READ_BATCH):
            batch = hashes[start:start + _CACHE_READ_BATCH]
            placeholders = ",".join("?" for _ in batch)
            rows = self.conn.execute(
                f"SELECT hash,text,vector FROM vectors WHERE model=? AND hash IN ({placeholders})",
                (self.model, *batch),
            )
            for digest, text, vector in rows:
                if expected[digest] != text:
                    raise ValueError('context cache text identity mismatch')
                values[text] = _valid(np.frombuffer(vector, dtype=np.float32))
        return values

    def put_many(self, items: Iterable[tuple[str, np.ndarray]]) -> None:
        """Import authenticated source-only cache entries in one transaction."""
        def rows():
            for text, vector in items:
                value = _valid(vector)
                yield (self.model, hashlib.sha256(text.encode()).hexdigest(), text, value.tobytes())
        with self.conn:
            self.conn.executemany('INSERT OR IGNORE INTO vectors VALUES (?,?,?,?)', rows())

    def count(self) -> int:
        return int(self.conn.execute('SELECT COUNT(*) FROM vectors WHERE model=?', (self.model,)).fetchone()[0])


def _resolve_vectors_from_cache(
    directory: Path,
    encoder: ContextEncoder,
    texts: list[str],
) -> dict[str, np.ndarray]:
    """Resolve exact-text normalized vectors via the persistent cache and encoder."""
    if not texts:
        return {}
    with ContextVectorCache(directory, encoder.spec) as cache:
        values = cache.get_many(texts)
        missing = [text for text in texts if text not in values]
        if missing:
            vectors = encoder.embed_passages(missing)
            if len(vectors) != len(missing):
                raise ValueError('contextual encoder returned mismatched vector count')
            new = {
                text: _normalize_raw(vector)
                for text, vector in zip(missing, vectors, strict=True)
            }
            cache.put_many(new.items())
            values.update(new)
    return values


def _path_priority(path: str) -> int:
    """Prioritize first-party source trees ahead of tests and docs during background/CPU encoding."""
    parts = Path(path).parts
    if not parts:
        return 2
    head = parts[0].lower()
    if head in {"src", "crates", "lib", "app", "pkg", "internal", "cmd", "packages", "core"}:
        return 0
    if head in {"tests", "test", "__tests__", "spec", "benches"}:
        return 2
    if head in {"docs", "doc", "examples", "samples"}:
        return 3
    return 1


_ON_DEMAND_CASCADE_LIMIT = 48


class _OnDemandContextualScores:
    """Two-stage on-demand contextual scorer: exact CodeRankEmbed on top-K, cached in SQLite."""

    def __init__(
        self,
        catalog: SourceCatalog,
        directory: Path,
        encoder: ContextEncoder,
        query_vectors: tuple[np.ndarray, np.ndarray],
        *,
        max_candidates: int = _ON_DEMAND_CASCADE_LIMIT,
        selector: Callable[[list[Any], int], list[int]] | None = None,
    ) -> None:
        self._catalog = catalog
        self._directory = directory
        self._encoder = encoder
        self._query_vectors = query_vectors
        self._max_candidates = max(1, int(max_candidates))
        self._selector = selector

    def propose(self, owners: Any, *, limit: int) -> list[Any]:
        # Static-600 (Potion-16M + BM25F + Exact, original + expanded) already covers
        # ~99-100% of top contextual proposals while avoiding multi-minute upfront encoding.
        return []

    def enrich(self, candidates: list[Any]) -> None:
        if not candidates:
            return
        n = len(candidates)
        if n <= self._max_candidates:
            selected_indices = list(range(n))
        elif self._selector is not None:
            ranked = self._selector(candidates, self._max_candidates)
            # Always keep exact hits and top-8 static RRF proposals alongside the static-forest shortlist.
            picked: list[int] = []
            seen_idx: set[int] = set()
            for idx, cand in enumerate(candidates):
                if cand.signals.get('exact'):
                    seen_idx.add(idx)
                    picked.append(idx)
            for idx in ranked:
                if len(picked) >= self._max_candidates:
                    break
                if 0 <= idx < n and idx not in seen_idx:
                    seen_idx.add(idx)
                    picked.append(idx)
            for idx in range(min(8, n)):
                if idx not in seen_idx:
                    seen_idx.add(idx)
                    picked.append(idx)
            selected_indices = picked
        else:
            selected_indices = list(range(self._max_candidates))

        needed: list[str] = []
        seen: set[str] = set()
        scored_items: list[tuple[Any, tuple[str, str, str]]] = []
        selected_set = set(selected_indices)
        for idx in selected_indices:
            candidate = candidates[idx]
            entity = candidate.entity
            passages = self._catalog.owners.get(entity)
            if not passages:
                continue
            fields = owner_text_fields(passages)
            full_t = full_owner_text_from_fields(entity.path, fields)
            views = owner_view_texts_from_fields(entity.path, fields)
            contract_t = views['contract']
            impl_t = views['implementation']
            scored_items.append((candidate, (full_t, contract_t, impl_t)))
            for t in (full_t, contract_t, impl_t):
                if t not in seen:
                    seen.add(t)
                    needed.append(t)
        resolved = _resolve_vectors_from_cache(self._directory, self._encoder, needed)
        orig_q, exp_q = self._query_vectors
        mins = {
            'fa': float('inf'), 'fb': float('inf'),
            'ca': float('inf'), 'cb': float('inf'),
            'ia': float('inf'), 'ib': float('inf'),
        }
        for candidate, (full_t, contract_t, impl_t) in scored_items:
            vf = resolved[full_t]
            vc = resolved[contract_t]
            vi = resolved[impl_t]
            fa = float(vf @ orig_q)
            fb = fa if exp_q is orig_q else float(vf @ exp_q)
            ca = float(vc @ orig_q)
            cb = ca if exp_q is orig_q else float(vc @ exp_q)
            ia = float(vi @ orig_q)
            ib = ia if exp_q is orig_q else float(vi @ exp_q)
            if fa < mins['fa']: mins['fa'] = fa
            if fb < mins['fb']: mins['fb'] = fb
            if ca < mins['ca']: mins['ca'] = ca
            if cb < mins['cb']: mins['cb'] = cb
            if ia < mins['ia']: mins['ia'] = ia
            if ib < mins['ib']: mins['ib'] = ib
            candidate.signals.update(
                cosine_code_original=fa,
                cosine_code_expanded=fb,
                cosine_code=max(fa, fb),
                cosine_view_contract_original=ca,
                cosine_view_contract_expanded=cb,
                cosine_view_implementation_original=ia,
                cosine_view_implementation_expanded=ib,
            )
        if len(selected_set) < n:
            floor = {
                k: (v - 0.05 if np.isfinite(v) else 0.0)
                for k, v in mins.items()
            }
            floor_code = max(floor['fa'], floor['fb'])
            for idx, candidate in enumerate(candidates):
                if idx in selected_set:
                    continue
                candidate.signals.update(
                    cosine_code_original=floor['fa'],
                    cosine_code_expanded=floor['fb'],
                    cosine_code=floor_code,
                    cosine_view_contract_original=floor['ca'],
                    cosine_view_contract_expanded=floor['cb'],
                    cosine_view_implementation_original=floor['ia'],
                    cosine_view_implementation_expanded=floor['ib'],
                )


class OnDemandContextualRetriever:
    """Serve search_best immediately on CPU using a fast two-stage contextual cascade."""

    def __init__(
        self,
        encoder: ContextEncoder,
        catalog: SourceCatalog,
        directory: Path,
        *,
        max_candidates: int = _ON_DEMAND_CASCADE_LIMIT,
        selector: Callable[[list[Any], int], list[int]] | None = None,
    ) -> None:
        self.encoder = encoder
        self._catalog = catalog
        self._directory = Path(directory)
        self._max_candidates = max_candidates
        self._selector = selector

    def score(
        self,
        query: str,
        expanded: str,
        owners: Any,
        *,
        generation: int,
        policy: Any,
    ) -> _OnDemandContextualScores:
        def encode(text: str) -> np.ndarray:
            vector = np.array(self.encoder.embed_query(text), dtype=np.float32, copy=True)
            norm = np.linalg.norm(vector)
            if not np.isfinite(vector).all() or not np.isfinite(norm) or norm <= 1e-9:
                raise ValueError('contextual query must have a finite, positive vector')
            return vector / norm

        orig_q = encode(query)
        exp_q = orig_q if expanded == query else encode(expanded)
        return _OnDemandContextualScores(
            self._catalog,
            self._directory,
            self.encoder,
            (orig_q, exp_q),
            max_candidates=self._max_candidates,
            selector=self._selector,
        )


def prepare_context(catalog: SourceCatalog, generation: int, encoder: ContextEncoder,
                    directory: Path, *, build: bool = True,
                    eager_views: bool = True,
                    max_build_missing: int | None = None,
                    progress: Callable[[str], None] | None = None) -> ContextualRetriever:
    """Reuse exact source projections or encode newly changed ones on CPU/GPU.

    Immutable snapshot files are published together after all vectors are ready.
    Generation comes from the caller's pinned source transaction. Cache entries
    never identify an owner by repository name or a query/expected answer.

    When ``eager_views=False``, only the full owner vectors needed for whole-repo
    proposals are precomputed; ``contract`` and ``implementation`` views are
    resolved on demand for the ranked candidate pool using the same cache and
    encoder, preserving exact bit-for-bit scores while skipping ~34% of upfront
    encoding tokens.
    """
    # Match canonical SQLite contextual owner ordering, including Unicode escapes.
    owner_records = {
        key: {'path': key.path, **key.to_dict()} for key in catalog.owners
    }
    owners = tuple(sorted(
        catalog.owners,
        key=lambda key: json.dumps(owner_records[key], sort_keys=True, separators=(',', ':')),
    ))
    if not owners:
        raise ValueError('cannot prepare contextual search without source owners')
    hashes = tuple(catalog.hashes[key.path] for key in owners)
    view_model = replace(encoder.model, document_projection=SOURCE_VIEW_PROJECTION).spec
    texts: list[str] = []
    text_priorities: list[int] = []
    lookup: dict[str, int] = {}
    view_names = ('full', *SOURCE_VIEW_NAMES) if eager_views else ('full',)
    indexes: dict[str, list[int]] = {name: [] for name in view_names}
    for key in owners:
        fields = owner_text_fields(catalog.owners[key])
        prio = _path_priority(key.path)
        entries = (
            {'full': full_owner_text_from_fields(key.path, fields),
             **owner_view_texts_from_fields(key.path, fields)}
            if eager_views
            else {'full': full_owner_text_from_fields(key.path, fields)}
        )
        for name, text in entries.items():
            digest = hashlib.sha256(text.encode()).hexdigest()
            if digest not in lookup:
                lookup[digest] = len(texts)
                texts.append(text)
                text_priorities.append(prio)
            elif texts[lookup[digest]] != text:
                raise ValueError('context source hash collision')
            else:
                slot = lookup[digest]
                if prio < text_priorities[slot]:
                    text_priorities[slot] = prio
            indexes[name].append(lookup[digest])
    identity: dict[str, Any] = {
        'schema': 1 if eager_views else 2,
        'model': encoder.spec.key,
        'view_model': view_model.key,
        'owners': [owner_records[key] for key in owners],
        'source_hashes': hashes,
        'texts': list(lookup),
        'indexes': indexes,
    }
    if not eager_views:
        identity['views'] = 'lazy'
    encoded = json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()
    snapshot_key = hashlib.sha256(encoded).hexdigest()
    destination = Path(directory)/'snapshots'/snapshot_key
    expected_artifacts = {'full.npy', 'views.npy'} if eager_views else {'full.npy'}
    if not destination.exists():
        if not build and max_build_missing is None:
            raise ModelPreparationError('No prepared contextual snapshot for the current source and runtime.')
        # When build=False with a delta budget, inspect cache first and only build
        # if the missing owner delta fits inside max_build_missing (e.g. a few edited files).
        if not build and max_build_missing is not None:
            with ContextVectorCache(directory, encoder.spec) as cache:
                missing_count = 0
                for start in range(0, len(texts), _CACHE_READ_BATCH):
                    batch = texts[start:start + _CACHE_READ_BATCH]
                    values = cache.get_many(batch)
                    missing_count += sum(1 for t in batch if t not in values)
                    if missing_count > max_build_missing:
                        raise ModelPreparationError(
                            'No prepared contextual snapshot for the current source and runtime.'
                        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix='prepare-', dir=destination.parent))
        try:
            # One deduplicated vector pool, then a contiguous full-owner matrix.
            pool_file = temporary / ('views.npy' if eager_views else '.pool.npy')
            pool = np.lib.format.open_memmap(pool_file, mode='w+', dtype=np.float32,
                                            shape=(len(texts), 768))
            reused = encoded_count = 0
            last_report = time.monotonic()
            if progress:
                if getattr(encoder, 'uses_gpu', False):
                    device_note = f"GPU ({encoder.providers[0]})"
                else:
                    workers = passage_worker_count(max(1, len(texts)))
                    device_note = f"CPU ({workers} workers)"
                progress(
                    f"Context vectors: 0/{len(texts)} across {len(owners)} source owners [{device_note}]."
                )
                if not getattr(encoder, 'uses_gpu', False) and Path('/dev/nvidia0').exists():
                    progress(
                        "Note: NVIDIA GPU detected, but onnxruntime is CPU-only; "
                        "install with onnxruntime-gpu (e.g. `ken reinstall --gpu`) "
                        "for ~20-50x faster contextual preparation."
                    )
            with ContextVectorCache(directory, encoder.spec) as cache:
                missing_entries: list[tuple[int, str]] = []
                for start in range(0, len(texts), _CACHE_READ_BATCH):
                    batch = texts[start:start + _CACHE_READ_BATCH]
                    values = cache.get_many(batch)
                    for index, text in enumerate(batch, start):
                        vector = values.get(text)
                        if vector is not None:
                            pool[index] = vector
                            reused += 1
                        else:
                            missing_entries.append((index, text))
                if missing_entries:
                    uses_gpu = bool(getattr(encoder, 'uses_gpu', False))
                    gpu_chunk = 256 if uses_gpu else 0
                    chunk_size = max(
                        _CACHE_BATCH,
                        gpu_chunk,
                        passage_worker_count(len(missing_entries)) * 16,
                    )
                    if uses_gpu:
                        # On GPU, keeping similar lengths in the same chunk minimizes batch padding.
                        missing_entries.sort(key=lambda item: len(item[1]), reverse=True)
                        chunks = [
                            missing_entries[start:start + chunk_size]
                            for start in range(0, len(missing_entries), chunk_size)
                        ]
                    else:
                        # On CPU, encode first-party source priorities first while stratifying
                        # lengths round-robin within each tier to avoid L3 thrashing.
                        chunks = []
                        by_prio: dict[int, list[tuple[int, str]]] = {}
                        for entry in missing_entries:
                            by_prio.setdefault(text_priorities[entry[0]], []).append(entry)
                        for prio_key in sorted(by_prio):
                            tier = by_prio[prio_key]
                            tier.sort(key=lambda item: len(item[1]), reverse=True)
                            num_chunks = max(1, (len(tier) + chunk_size - 1) // chunk_size)
                            chunks.extend(tier[c::num_chunks] for c in range(num_chunks))
                    encode_started = time.monotonic()
                    for chunk in chunks:
                        chunk_texts = [text for _, text in chunk]
                        vectors = encoder.embed_passages(chunk_texts)
                        if len(vectors) != len(chunk):
                            raise ValueError('contextual encoder returned mismatched vector count')
                        new: dict[str, np.ndarray] = {}
                        for (index, text), vector in zip(chunk, vectors, strict=True):
                            normalized = _normalize_raw(vector)
                            pool[index] = normalized
                            new[text] = normalized
                        if new:
                            cache.put_many(new.items())
                            encoded_count += len(new)
                        done = reused + encoded_count
                        now = time.monotonic()
                        if progress and (done == len(texts) or now - last_report >= 5):
                            remaining = len(texts) - done
                            if remaining > 0:
                                rate = encoded_count / max(now - encode_started, 1e-6)
                                eta = remaining / max(rate, 1e-6)
                                progress(
                                    f"Context vectors: {done}/{len(texts)} "
                                    f"({reused} reused, {encoded_count} encoded, {rate:.1f}/s, ~{eta:.0f}s left)."
                                )
                            else:
                                progress(
                                    f"Context vectors: {done}/{len(texts)} "
                                    f"({reused} reused, {encoded_count} encoded)."
                                )
                            last_report = now
                elif progress:
                    progress(
                        f"Context vectors: {len(texts)}/{len(texts)} "
                        f"({reused} reused, 0 encoded)."
                    )
            pool.flush()
            np.save(temporary/'full.npy', pool[indexes['full']], allow_pickle=False)
            del pool
            if not eager_views:
                pool_file.unlink(missing_ok=True)
            manifest = {'identity_sha256': snapshot_key, 'artifacts': {
                name: _sha(temporary/name) for name in sorted(expected_artifacts)}}
            (temporary/'manifest.json').write_text(json.dumps(manifest, sort_keys=True))
            try:
                temporary.rename(destination)
            except FileExistsError:
                pass  # Another process published the same immutable source key.
        finally:
            shutil.rmtree(temporary, ignore_errors=True)
    elif progress:
        progress("Reusing the prepared contextual snapshot.")
    manifest = json.loads((destination/'manifest.json').read_text())
    if manifest.get('identity_sha256') != snapshot_key or set(manifest.get('artifacts', {})) != expected_artifacts:
        raise ValueError('context artifact manifest mismatch')
    for name, digest in manifest['artifacts'].items():
        if _sha(destination/name) != digest:
            raise ValueError('context artifact hash mismatch; remove this snapshot and prepare again')
    full = OwnerVectorSnapshot(encoder.spec, generation, owners, hashes,
                              np.load(destination/'full.npy', mmap_mode='r', allow_pickle=False))
    views: SourceViewProvider
    if eager_views:
        views = SourceViewSnapshot(view_model, generation, owners, hashes,
            np.load(destination/'views.npy', mmap_mode='r', allow_pickle=False),
            {name: np.asarray(indexes[name], dtype=np.int64) for name in SOURCE_VIEW_NAMES}, encoder.spec)
    else:
        # Reuse already-loaded full vectors directly: for ~78% of owners (those without
        # docstrings), the 'implementation' view text is byte-identical to 'full'.
        preloaded = {texts[indexes['full'][i]]: full.matrix[i] for i in range(len(owners))}
        views = LazySourceViewSnapshot(
            view_model,
            generation,
            owners,
            hashes,
            encoder.spec,
            int(full.matrix.shape[1]),
            texts_for=lambda key: owner_view_texts_from_fields(key.path, owner_text_fields(catalog.owners[key])),
            resolve_vectors=lambda needed: _resolve_vectors_from_cache(Path(directory), encoder, needed),
            preloaded_vectors=preloaded,
        )
    return ContextualRetriever(encoder, full, source_views=views)
