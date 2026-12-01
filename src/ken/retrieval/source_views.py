"""Registered contributions of one owner, scored only after owner proposals."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Protocol

import numpy as np

from ken.retrieval.description import OwnerDescription
from ken.retrieval.model import Candidate, EntityKey
from ken.retrieval.profile import EncoderSpec

SOURCE_VIEW_NAMES = ('contract', 'implementation')
SOURCE_VIEW_PROJECTION = 'own-contract-full-doc-empty-source-and-docless-owned-implementation-prefix512-v1'


def owner_view_texts_from_fields(path: str, fields: Mapping[str, str]) -> dict[str, str]:
    header = [path, fields['identity'], fields['signature']]
    return {
        'contract': '\n'.join([*header, 'Documentation: '+fields['documentation'], 'Source:', '']),
        'implementation': '\n'.join([*header, 'Documentation: ', 'Source:', fields['implementation']]),
    }


def owner_view_texts(description: OwnerDescription) -> dict[str, str]:
    return owner_view_texts_from_fields(description.entity.path, description.fields)


class SourceViewProvider(Protocol):
    model: EncoderSpec
    generation: int
    owners: tuple[EntityKey, ...]
    source_hashes: tuple[str, ...]
    query_model: EncoderSpec

    @property
    def dimension(self) -> int: ...

    def enrich(self, candidates: Sequence[Candidate], original: np.ndarray,
               expanded: np.ndarray) -> None: ...


@dataclass(frozen=True)
class SourceViewSnapshot:
    """All owners share a deduplicated, optionally read-only mapped vector pool.

    The caller verifies the registered source-file and vector artifact hashes
    before constructing this snapshot. Mutable arrays are detached; read-only
    memmaps stay mapped, so scoring does not require another complete heap copy.
    """
    model: EncoderSpec
    generation: int
    owners: tuple[EntityKey, ...]
    source_hashes: tuple[str, ...]
    matrix: np.ndarray
    rows: Mapping[str, np.ndarray]
    query_model: EncoderSpec

    def __post_init__(self) -> None:
        if self.model == self.query_model:
            raise ValueError('separate source views require their distinct projection identity')
        if (self.generation < 0 or not self.owners or len(set(self.owners)) != len(self.owners)
                or len(self.source_hashes) != len(self.owners) or not all(self.source_hashes)):
            raise ValueError('source views require unique owners and source versions')
        versions: dict[str, str] = {}
        for owner, digest in zip(self.owners, self.source_hashes, strict=True):
            if versions.setdefault(owner.path, digest) != digest:
                raise ValueError('source views contain mixed source versions')
        mapped = (isinstance(self.matrix, np.memmap) and self.matrix.mode == 'r'
                  and self.matrix.dtype == np.float32 and not self.matrix.flags.writeable)
        matrix = self.matrix if mapped else np.array(self.matrix, dtype=np.float32, copy=True)
        if matrix.ndim != 2 or not matrix.size:
            raise ValueError('nonempty source view vectors required')
        for start in range(0, len(matrix), 4096):
            chunk = matrix[start:start+4096]
            if (not np.isfinite(chunk).all()
                    or not np.allclose(np.linalg.norm(chunk, axis=1), 1., atol=1e-5)):
                raise ValueError('source view vectors must be finite and normalized')
        if set(self.rows) != set(SOURCE_VIEW_NAMES):
            raise ValueError('both registered source views are required')
        rows = {}
        for name in SOURCE_VIEW_NAMES:
            indexes = np.asarray(self.rows[name])
            if (indexes.shape != (len(self.owners),) or indexes.dtype.kind not in 'iu'
                    or np.any(indexes < 0) or np.any(indexes >= len(matrix))):
                raise ValueError('source view rows must identify a vector for every owner')
            indexes = np.array(indexes, dtype=np.int64, copy=True)
            indexes.setflags(write=False)
            rows[name] = indexes
        matrix.setflags(write=False)
        object.__setattr__(self, 'matrix', matrix)
        object.__setattr__(self, 'rows', MappingProxyType(rows))

    @property
    def dimension(self) -> int:
        return int(self.matrix.shape[1])

    def enrich(self, candidates: Sequence[Candidate], original: np.ndarray,
               expanded: np.ndarray) -> None:
        if not candidates:
            return
        lookup = {owner: i for i, owner in enumerate(self.owners)}
        indexes = [lookup[c.entity] for c in candidates]
        for name in SOURCE_VIEW_NAMES:
            # Gather only the combined proposal pool, preserving its order.
            vectors = self.matrix[self.rows[name][indexes]]
            a = vectors @ original
            b = a if expanded is original else vectors @ expanded
            for candidate, x, y in zip(candidates, a, b, strict=True):
                candidate.signals.update({f'cosine_view_{name}_original': float(x),
                                          f'cosine_view_{name}_expanded': float(y)})


class LazySourceViewSnapshot:
    """Resolve contract/implementation view vectors on demand for ranked candidates.

    Avoids pre-encoding source views for owners never reached by a query while
    producing bit-for-bit identical scores via the same vector cache and encoder.
    """

    def __init__(
        self,
        model: EncoderSpec,
        generation: int,
        owners: tuple[EntityKey, ...],
        source_hashes: tuple[str, ...],
        query_model: EncoderSpec,
        dimension: int,
        texts_for: Callable[[EntityKey], Mapping[str, str]],
        resolve_vectors: Callable[[list[str]], Mapping[str, np.ndarray]],
        preloaded_vectors: Mapping[str, np.ndarray] | None = None,
    ) -> None:
        if model == query_model:
            raise ValueError('separate source views require their distinct projection identity')
        if (generation < 0 or not owners or len(set(owners)) != len(owners)
                or len(source_hashes) != len(owners) or not all(source_hashes)):
            raise ValueError('source views require unique owners and source versions')
        if dimension <= 0:
            raise ValueError('nonempty source view vectors required')
        versions: dict[str, str] = {}
        for owner, digest in zip(owners, source_hashes, strict=True):
            if versions.setdefault(owner.path, digest) != digest:
                raise ValueError('source views contain mixed source versions')
        self.model = model
        self.generation = generation
        self.owners = owners
        self.source_hashes = source_hashes
        self.query_model = query_model
        self._dimension = int(dimension)
        self._owner_set = frozenset(owners)
        self._texts_for = texts_for
        self._resolve_vectors = resolve_vectors
        self._owner_texts: dict[EntityKey, dict[str, str]] = {}
        self._vectors: dict[str, np.ndarray] = dict(preloaded_vectors) if preloaded_vectors else {}
        self._max_view_candidates = 64

    @property
    def dimension(self) -> int:
        return self._dimension

    def enrich(self, candidates: Sequence[Candidate], original: np.ndarray,
               expanded: np.ndarray) -> None:
        if not candidates:
            return
        n = len(candidates)
        if n <= self._max_view_candidates:
            active_set = set(range(n))
        else:
            # Score views on top candidates by contextual full cosine + exact + top-16 RRF
            # so first-query latency stays bounded (~1s) instead of encoding 600-1200 views.
            by_code = sorted(
                range(n),
                key=lambda i: -candidates[i].signals.get('cosine_code', float('-inf')),
            )
            active_set = {
                i for i, c in enumerate(candidates) if c.signals.get('exact')
            }
            for i in range(min(16, n)):
                active_set.add(i)
            for i in by_code:
                if len(active_set) >= self._max_view_candidates:
                    break
                active_set.add(i)

        needed_texts: list[str] = []
        seen_missing: set[str] = set()
        per_view: dict[str, list[tuple[int, str]]] = {name: [] for name in SOURCE_VIEW_NAMES}
        for idx, candidate in enumerate(candidates):
            entity = candidate.entity
            if entity not in self._owner_set:
                raise KeyError(entity)
            if idx not in active_set:
                continue
            views = self._owner_texts.get(entity)
            if views is None:
                raw = self._texts_for(entity)
                if set(raw) != set(SOURCE_VIEW_NAMES):
                    raise ValueError('both registered source views are required')
                views = {name: raw[name] for name in SOURCE_VIEW_NAMES}
                self._owner_texts[entity] = views
            for name in SOURCE_VIEW_NAMES:
                text = views[name]
                per_view[name].append((idx, text))
                if text not in self._vectors and text not in seen_missing:
                    seen_missing.add(text)
                    needed_texts.append(text)
        if needed_texts:
            resolved = self._resolve_vectors(needed_texts)
            for text in needed_texts:
                vec = np.asarray(resolved[text], dtype=np.float32)
                if (vec.shape != (self._dimension,) or not np.isfinite(vec).all()
                        or not np.isclose(np.linalg.norm(vec), 1., rtol=1e-5, atol=1e-5)):
                    raise ValueError('source view vectors must be finite and normalized')
                vec = np.array(vec, dtype=np.float32, copy=True)
                vec.setflags(write=False)
                self._vectors[text] = vec
        for name in SOURCE_VIEW_NAMES:
            entries = per_view[name]
            vectors = np.stack([self._vectors[text] for _, text in entries])
            a = vectors @ original
            b = a if expanded is original else vectors @ expanded
            min_a = float(np.min(a)) - 0.05
            min_b = float(np.min(b)) - 0.05
            for (idx, _), x, y in zip(entries, a, b, strict=True):
                candidates[idx].signals.update({f'cosine_view_{name}_original': float(x),
                                                f'cosine_view_{name}_expanded': float(y)})
            if len(active_set) < n:
                for idx, candidate in enumerate(candidates):
                    if idx not in active_set:
                        candidate.signals.update({f'cosine_view_{name}_original': min_a,
                                                  f'cosine_view_{name}_expanded': min_b})
