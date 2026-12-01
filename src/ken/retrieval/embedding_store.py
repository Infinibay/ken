"""Immutable embedding artifacts published in the existing SQLite/WAL lifecycle."""
from __future__ import annotations

import hashlib
import itertools
import os
import sqlite3
import uuid
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass

import numpy as np

from ken.retrieval.storage import generation


def _hash_unique_texts(unique_texts: list[str]) -> list[str]:
    """Compute SHA-256 hex digests, using threads for large batches (OpenSSL releases GIL)."""
    n = len(unique_texts)
    if n < 2048:
        sha256 = hashlib.sha256
        return [sha256(t.encode()).hexdigest() for t in unique_texts]
    workers = min(8, os.cpu_count() or 1)
    if workers <= 1:
        sha256 = hashlib.sha256
        return [sha256(t.encode()).hexdigest() for t in unique_texts]
    chunk = (n + workers - 1) // workers
    slices = [unique_texts[i : i + chunk] for i in range(0, n, chunk)]

    def _hash_slice(items: list[str]) -> list[str]:
        sha = hashlib.sha256
        return [sha(t.encode()).hexdigest() for t in items]

    out: list[str] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for part in pool.map(_hash_slice, slices):
            out.extend(part)
    return out


class IndexVersionError(ValueError):
    """An explicit profile cannot be served by the stored embedding revision."""


@dataclass(frozen=True)
class VectorView:
    ids: tuple[int, ...]
    matrix: np.ndarray
    model_revision: str


@dataclass(frozen=True)
class RetrievalSnapshot:
    generation: int


@contextmanager
def retrieval_snapshot(conn: sqlite3.Connection) -> Iterator[RetrievalSnapshot]:
    """Rows and vectors share one MVCC snapshot, including concurrent reclamation.

    Like other Ken connection users, callers serialize a shared connection or
    give each concurrent request its own connection. No mapped slot is reused.
    The savepoint preserves a caller's surrounding transaction.
    """
    name = "retrieval_" + uuid.uuid4().hex
    conn.execute("SAVEPOINT " + name)
    try:
        yield RetrievalSnapshot(generation(conn))
    finally:
        conn.execute("RELEASE SAVEPOINT " + name)


def put_embeddings(conn: sqlite3.Connection, view: str, model_revision: str,
                   texts: Mapping[int, str], vectors: Mapping[int, np.ndarray]) -> None:
    if not conn.in_transaction:
        raise ValueError("embedding publication requires a transaction")
    if view not in ("identity", "behavior") or not model_revision:
        raise ValueError("view and immutable model revision required")
    if texts.keys() != vectors.keys():
        raise ValueError("embedding text/vector ids differ")
    pids = list(vectors.keys())
    dimension: int | None = None
    prepared_hashes: list[str] = []
    unique_artifacts: dict[str, memoryview | bytes] = {}
    matrix_ref: np.ndarray | None = None
    if pids:
        text_to_slot: dict[str, int] = {}
        unique_texts: list[str] = []
        unique_arrays: list[np.ndarray] = []
        pid_slots: list[int] = []
        for pid in pids:
            array = np.asarray(vectors[pid], dtype=np.float32)
            if array.ndim != 1 or not array.size:
                raise ValueError("embedding must be a finite, nonempty vector")
            if dimension is not None and array.size != dimension:
                raise ValueError("mixed embedding dimensions")
            dimension = int(array.size)
            text = texts[pid]
            slot = text_to_slot.get(text)
            if slot is None:
                slot = len(unique_texts)
                text_to_slot[text] = slot
                unique_texts.append(text)
                unique_arrays.append(array)
            else:
                # Still reject non-finite or zero duplicate vectors if caller passed inconsistent data.
                if not np.isfinite(array).all() or float(np.dot(array, array)) <= 0.0:
                    raise ValueError("embedding must be a finite, nonempty vector")
            pid_slots.append(slot)
        unique_digests = _hash_unique_texts(unique_texts)
        prepared_hashes = [unique_digests[s] for s in pid_slots]
        matrix = np.ascontiguousarray(np.stack(unique_arrays, axis=0), dtype=np.float32)
        if not np.isfinite(matrix).all():
            raise ValueError("embedding must be a finite, nonempty vector")
        norms = np.linalg.norm(matrix, axis=1)
        if not np.all(norms > 0):
            raise ValueError("embedding must have a positive norm")
        matrix /= norms[:, None]
        matrix_ref = matrix
        for idx, digest in enumerate(unique_digests):
            unique_artifacts[digest] = memoryview(matrix[idx])
    for start in range(0, len(pids), 4000):
        batch = pids[start : start + 4000]
        found = conn.execute(
            "SELECT COUNT(*) FROM ci_passages WHERE id IN (" + ",".join("?" for _ in batch) + ")",
            batch,
        ).fetchone()[0]
        if found != len(batch):
            raise IndexVersionError("source changed while encoding; reindex the retrieval profile")
    if dimension is not None and (
        conn.execute(
            "SELECT 1 FROM ci_retrieval_embeddings "
            "WHERE view=? AND model_revision=? AND dimension < ? LIMIT 1",
            (view, model_revision, dimension),
        ).fetchone() is not None
        or conn.execute(
            "SELECT 1 FROM ci_retrieval_embeddings "
            "WHERE view=? AND model_revision=? AND dimension > ? LIMIT 1",
            (view, model_revision, dimension),
        ).fetchone() is not None
    ):
        raise IndexVersionError("model dimension changed; reindex with an immutable revision")
    if unique_artifacts:
        assert dimension is not None
        # Sort by text_hash so UNIQUE(view, model_revision, text_hash) appends at the right
        # edge of its B-tree instead of triggering tens of thousands of random page splits.
        artifact_rows = [
            (view, model_revision, text_hash, int(dimension), blob)
            for text_hash, blob in sorted(unique_artifacts.items())
        ]
        # 5 params/row -> 500 rows = 2,500 params (well below SQLite's 32,766 limit).
        # RETURNING avoids a second SELECT pass for every freshly inserted artifact.
        chain = itertools.chain.from_iterable
        cur = conn.cursor()
        cur.row_factory = None
        artifact_ids: dict[str, int] = {}
        batch_sz = 500
        full_end = (len(artifact_rows) // batch_sz) * batch_sz
        if full_end:
            sql_full = (
                "INSERT INTO ci_retrieval_embeddings(view,model_revision,text_hash,dimension,embedding) VALUES "
                + ",".join("(?,?,?,?,?)" for _ in range(batch_sz))
                + " ON CONFLICT(view,model_revision,text_hash) DO NOTHING RETURNING text_hash, id"
            )
            for start in range(0, full_end, batch_sz):
                for text_hash, artifact_id in cur.execute(
                    sql_full, tuple(chain(artifact_rows[start : start + batch_sz]))
                ):
                    artifact_ids[text_hash] = int(artifact_id)
        if full_end < len(artifact_rows):
            rem = artifact_rows[full_end:]
            sql_rem = (
                "INSERT INTO ci_retrieval_embeddings(view,model_revision,text_hash,dimension,embedding) VALUES "
                + ",".join("(?,?,?,?,?)" for _ in range(len(rem)))
                + " ON CONFLICT(view,model_revision,text_hash) DO NOTHING RETURNING text_hash, id"
            )
            for text_hash, artifact_id in cur.execute(sql_rem, tuple(chain(rem))):
                artifact_ids[text_hash] = int(artifact_id)
        if len(artifact_ids) < len(unique_artifacts):
            missing_hashes = [h for h in unique_artifacts if h not in artifact_ids]
            for start in range(0, len(missing_hashes), 1000):
                hash_batch = missing_hashes[start : start + 1000]
                rows = cur.execute(
                    "SELECT text_hash, id FROM ci_retrieval_embeddings "
                    "WHERE view=? AND model_revision=? AND text_hash IN ("
                    + ",".join("?" for _ in hash_batch)
                    + ")",
                    (view, model_revision, *hash_batch),
                )
                for text_hash, artifact_id in rows:
                    artifact_ids[text_hash] = int(artifact_id)
        pv_rows = sorted(
            (pid, view, artifact_ids[text_hash])
            for pid, text_hash in zip(pids, prepared_hashes, strict=True)
        )
        pv_batch_sz = 1000
        pv_full = (len(pv_rows) // pv_batch_sz) * pv_batch_sz
        if pv_full:
            sql_pv_full = (
                "INSERT INTO ci_passage_vectors(passage_id,view,embedding_id) VALUES "
                + ",".join("(?,?,?)" for _ in range(pv_batch_sz))
                + " ON CONFLICT(passage_id,view) DO UPDATE SET embedding_id=excluded.embedding_id"
            )
            for start in range(0, pv_full, pv_batch_sz):
                conn.execute(sql_pv_full, tuple(chain(pv_rows[start : start + pv_batch_sz])))
        if pv_full < len(pv_rows):
            rem_pv = pv_rows[pv_full:]
            sql_pv_rem = (
                "INSERT INTO ci_passage_vectors(passage_id,view,embedding_id) VALUES "
                + ",".join("(?,?,?)" for _ in range(len(rem_pv)))
                + " ON CONFLICT(passage_id,view) DO UPDATE SET embedding_id=excluded.embedding_id"
            )
            conn.execute(sql_pv_rem, tuple(chain(rem_pv)))
    del matrix_ref
    if pids:
        conn.execute("INSERT INTO meta(key,value) VALUES ('retrieval_generation','1') "
                     "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1")


def load_vectors(conn: sqlite3.Connection, view: str, model_revision: str) -> VectorView:
    cur = conn.cursor()
    cur.row_factory = None
    rows = cur.execute(
        "SELECT v.passage_id, e.model_revision, e.dimension, e.embedding "
        "FROM ci_passage_vectors v "
        "JOIN ci_retrieval_embeddings e ON e.id=v.embedding_id WHERE v.view=? "
        "ORDER BY v.passage_id",
        (view,),
    ).fetchall()
    if any(row[1] != model_revision for row in rows):
        raise IndexVersionError(f"{view} model revision mismatch; reindex the retrieval profile")
    ids = tuple(int(row[0]) for row in rows)
    if rows:
        dim = int(rows[0][2])
        if any(int(row[2]) != dim for row in rows):
            raise IndexVersionError("mixed vector dimensions; reindex the retrieval profile")
        expected_bytes = dim * 4
        matrix = np.empty((len(rows), dim), dtype=np.float32)
        for i, row in enumerate(rows):
            blob = row[3]
            if len(blob) != expected_bytes:
                raise IndexVersionError("invalid embedding bytes; reindex the retrieval profile")
            matrix[i] = np.frombuffer(blob, dtype=np.float32)
        if not np.isfinite(matrix).all():
            raise IndexVersionError("invalid embedding bytes; reindex the retrieval profile")
    else:
        matrix = np.empty((0, 0), dtype=np.float32)
    matrix.setflags(write=False)
    return VectorView(ids, matrix, model_revision)


def pending_texts(conn: sqlite3.Connection, view: str, revision: str,
                   texts: Mapping[int, str]) -> dict[int, str]:
    cur = conn.cursor()
    cur.row_factory = None
    current = {row[0]: (row[1], row[2]) for row in cur.execute(
        "SELECT v.passage_id,e.model_revision,e.text_hash FROM ci_passage_vectors v "
        "JOIN ci_retrieval_embeddings e ON e.id=v.embedding_id WHERE v.view=?", (view,))}
    if not current:
        return dict(texts)
    hash_cache: dict[str, str] = {}
    out: dict[int, str] = {}
    for pid, text in texts.items():
        digest = hash_cache.get(text)
        if digest is None:
            digest = hashlib.sha256(text.encode()).hexdigest()
            hash_cache[text] = digest
        if current.get(pid) != (revision, digest):
            out[pid] = text
    return out


def cached_embeddings(conn: sqlite3.Connection, view: str, revision: str,
                       texts: list[str]) -> dict[str, np.ndarray]:
    by_hash = {hashlib.sha256(text.encode()).hexdigest(): text for text in texts}
    hashes = list(by_hash)
    result = {}
    for start in range(0, len(hashes), 256):
        batch = hashes[start:start + 256]
        rows = conn.execute(
            "SELECT text_hash,dimension,embedding FROM ci_retrieval_embeddings "
            "WHERE view=? AND model_revision=? AND text_hash IN (" + ",".join("?" for _ in batch) + ")",
            (view, revision, *batch),
        )
        for digest, dimension, blob in rows:
            vector = np.frombuffer(blob, dtype=np.float32)
            if vector.size != dimension or not np.isfinite(vector).all() or float(np.linalg.norm(vector)) <= 0:
                raise IndexVersionError("invalid cached artifact; rebuild retrieval embeddings")
            result[by_hash[digest]] = vector
    return result


def reclaim_embeddings(conn: sqlite3.Connection, retired: Sequence[int] | None = None) -> int:
    """Delete unreferenced artifacts; WAL keeps prior readers' versions alive."""
    if not conn.in_transaction:
        raise ValueError("reclamation requires a transaction")
    sql = ("DELETE FROM ci_retrieval_embeddings WHERE NOT EXISTS "
           "(SELECT 1 FROM ci_passage_vectors v WHERE v.embedding_id=ci_retrieval_embeddings.id)")
    if retired is None:
        return conn.execute(sql).rowcount
    count = 0
    for start in range(0, len(retired), 256):
        batch = retired[start:start + 256]
        count += conn.execute(sql + " AND id IN (" + ",".join("?" for _ in batch) + ")", batch).rowcount
    return count
