"""Initial + incremental code index.

The pipeline per file:
  1. Read bytes, hash with blake2b-256.
  2. Skip if `ci_files.content_hash + parser_version` already match
     (idempotent re-run, infinidev-style).
  3. Pick a language by extension; fall back to "treat as plain text"
     (no symbols, but the file row is created so context-rank can score
     it via path / mtime even without parsing).
  4. Run the parser, persist file + symbols + imports atomically.
  5. If an embedder was supplied, embed every symbol plus the file as a
     whole, store as float32 BLOB.

Files are processed in **chunks**, and step 5 happens once per chunk
rather than once per file. Every embedder here has a fixed per-call cost
— tokeniser setup, array allocation, for the model backends a padded
forward pass — that dwarfs the marginal cost of one more text. Encoding
file-by-file spent that cost on batches averaging six texts: profiled on
a 751-file project it ran at 1 243 texts/s against the ~10 000 texts/s
the same embedder reaches when handed a real batch, and embedding was
60% of the whole install. Chunking is the only change; each file still
gets its own transaction, and vectors are unaffected because every
backend encodes each text independently (the static table has an
explicit test for that, and the model backends mask their padding).

Callers that don't pass an embedder (e.g. `ken install` on a slow
laptop) get structural-only indexing; the daemon's IndexQueue passes
its lazy embedder so live edits get embeddings on the spot.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import sqlite3
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ken.nametokens import (
    KIND_FILE,
    KIND_SYMBOL,
    NAME_TOKEN_VERSION,
    file_tokens,
    project_stopwords,
    symbol_tokens,
)
from ken.parsers import detect_language

if TYPE_CHECKING:  # pragma: no cover
    from ken.embedder import Embedder
    from ken.retrieval.model import Passage
    from ken.retrieval.passages import PassagePolicy
    from ken.retrieval.indexing import PreparedProjection
    from ken.retrieval.profile import Encoder, RetrievalProfile
    from ken.retrieval.storage import PreparedPassageRecord

logger = logging.getLogger("ken.indexer")

PARSER_VERSION = 11


@dataclass
class IndexStats:
    visited: int = 0
    parsed: int = 0
    unchanged: int = 0
    skipped_no_lang: int = 0
    skipped_binary: int = 0
    skipped_too_large: int = 0
    skipped_io_error: int = 0
    symbols: int = 0
    imports: int = 0
    elapsed_s: float = 0.0


# Safety margin (ns) before trusting mtime equality to skip reading/hashing
# file bytes (prevents "racy-git" misses when a file is rewritten inside the
# same coarse kernel filesystem timestamp tick).
_MTIME_SAFETY_NS = 50_000_000


def _is_binary_bytes(data: bytes) -> bool:
    """Fast heuristic for non-text blobs: NUL byte in the leading 8 KiB."""
    return b"\x00" in data[:8192]


@dataclass(frozen=True)
class _CachedFileState:
    id: int
    language: str | None
    mtime: int
    content_hash: bytes
    parser_version: int
    has_emb: bool
    ext_ver: int | None
    tok_ver: str | None
    max_tok: int | None


def _preload_file_states(conn: sqlite3.Connection) -> dict[str, _CachedFileState]:
    """Load existing file index metadata in one bulk query instead of 2 queries/file."""
    cur = conn.cursor()
    cur.row_factory = None
    rows = cur.execute(
        "SELECT f.path, f.id, f.language, f.mtime, f.content_hash, f.parser_version, "
        "       (f.embedding IS NOT NULL OR f.vec_slot IS NOT NULL), "
        "       r.extractor_version, r.tokenizer_version, r.max_tokens "
        "FROM ci_files f LEFT JOIN ci_retrieval_files r ON r.file_id = f.id"
    ).fetchall()
    return {
        row[0]: _CachedFileState(
            id=int(row[1]),
            language=row[2],
            mtime=int(row[3]),
            content_hash=bytes(row[4]),
            parser_version=int(row[5]),
            has_emb=bool(row[6]),
            ext_ver=int(row[7]) if row[7] is not None else None,
            tok_ver=str(row[8]) if row[8] is not None else None,
            max_tok=int(row[9]) if row[9] is not None else None,
        )
        for row in rows
    }


# How many files are read and parsed before their texts are embedded together.
# The only thing this trades is peak memory against per-call embedder overhead,
# and the memory is small: file bytes are dropped as soon as the parser has run,
# so a chunk holds parse results and a few thousand short strings. 128 files is
# roughly 1 500 texts on a real project — far past the point where the fixed
# per-call cost stops mattering, and far short of anything a laptop notices.
_EMBED_CHUNK_FILES = 128

# Parsing is the other half of an install and it is embarrassingly parallel, but
# only across *processes*: py-tree-sitter holds the GIL for the duration of a
# parse, so a thread pool measured 0.72-0.81x — slower than serial, purely from
# contention. A process pool measured 5.1x on 637 files with the `spawn` start
# method and 7.0x with `fork`.
#
# `spawn` is used anyway. `fork` in a process that has already loaded BLAS and
# ONNX Runtime thread pools can deadlock in the child, and the 1.4x it would buy
# is not worth a hang that only reproduces on someone else's machine. The cost
# of `spawn` is one interpreter start per worker, which is why the pool is
# created once per `index_files` call and only when there is enough work to pay
# for it — the daemon re-indexing a single edited file stays serial.
_PARALLEL_MIN_FILES = 64


def _parse_job(job: tuple[str, str, bytes]):
    """Parse one file in a worker process. Module-level so it can be pickled.

    Returns ``None`` on any parser failure, which the caller reports exactly as
    the serial path does — a worker must not be able to abort an install.
    """
    from ken.parsers import LANGUAGE_BY_EXT

    language, rel_posix, data = job
    fn = next((f for lang, f in LANGUAGE_BY_EXT.values() if lang == language), None)
    if fn is None:  # pragma: no cover - the caller only sends known languages
        return None
    try:
        return fn(data, rel_posix)
    except Exception:
        return None


def _parse_and_prepare_job(job: tuple[str, str, bytes, int | None, bool]):
    """Parse one file and optionally extract/prepare lexical passages in a worker process."""
    language, rel_posix, data, lexical_max_tokens, include_passages = job
    parsed = _parse_job((language, rel_posix, data))
    if parsed is None:
        return None
    # Canonical persistence includes scopes that compact outlines omit.
    known = {(s.kind, s.qualname, s.line_start) for s in parsed.symbols}
    for scope in parsed.scopes:
        s = scope.symbol
        if (s.kind, s.qualname, s.line_start) not in known:
            parsed.symbols.append(s)
            known.add((s.kind, s.qualname, s.line_start))
    parsed.symbols.sort(key=lambda s: (s.line_start, -s.line_end))
    source_sha256 = hashlib.sha256(data).hexdigest()
    if lexical_max_tokens is None:
        return (parsed, source_sha256, None, None)
    from ken.retrieval.passages import PassagePolicy, extract_passages
    from ken.retrieval.storage import prepare_passage_records

    passages = extract_passages(
        data, parsed, path=rel_posix, language=language or "text",
        policy=PassagePolicy(max_tokens=lexical_max_tokens),
    )
    prepared = prepare_passage_records(passages)
    return (parsed, source_sha256, passages if include_passages else None, prepared)


def _plain_prepare_job(job: tuple[str, bytes, int, bool]):
    """Extract and pre-tokenize passages for a plain-text file in a worker process."""
    from ken.parsers.types import ParsedFile
    from ken.retrieval.passages import PassagePolicy, extract_passages
    from ken.retrieval.storage import prepare_passage_records

    rel_posix, data, lexical_max_tokens, include_passages = job
    intent_texts = _plain_text_intents(rel_posix, data)
    source_sha256 = hashlib.sha256(data).hexdigest()
    passages = extract_passages(
        data, ParsedFile(), path=rel_posix,
        policy=PassagePolicy(max_tokens=lexical_max_tokens),
    )
    prepared = prepare_passage_records(passages)
    return (intent_texts, source_sha256, passages if include_passages else None, prepared)


def _worker_count(n_files: int) -> int:
    """How many parser processes to run, or 0 for serial.

    ``KEN_INDEX_WORKERS`` overrides: ``0`` disables the pool entirely, which is
    the escape hatch for a sandbox that forbids process creation or a host that
    embeds ken from an unguarded ``__main__``.
    """
    override = os.environ.get("KEN_INDEX_WORKERS")
    if override:
        try:
            return max(0, int(override))
        except ValueError:
            pass
    if n_files < _PARALLEL_MIN_FILES:
        return 0
    cpus = os.cpu_count() or 1
    if cpus < 2:
        return 0
    # Workers handle parsing, passage extraction, JSON encoding, and lexical tokenization.
    return min(24, cpus - 1, max(2, n_files // 32))


@dataclass
class _Pending:
    """One file, read and parsed, waiting for its vectors and its write.

    ``slots`` names where each embedded vector belongs, parallel to ``texts``,
    so the flat batch handed to the embedder can be taken apart again without
    anyone having to keep two orderings in their head.
    """

    rel: str
    language: str | None
    content_hash: bytes
    mtime_ns: int
    size_bytes: int = 0
    is_new: bool = False
    stopwords: set[str] = field(default_factory=set)  # project-name tokens
    order: int = 0                        # position in the chunk, for progress
    parsed: object | None = None          # ParsedFile, for the parsed branch
    intent_texts: list[str] | None = None  # plain-text branch only
    texts: list[str] = field(default_factory=list)
    slots: list[tuple] = field(default_factory=list)
    #: Vectors as arrays, for the vector store.
    vecs: dict[tuple, "np.ndarray"] = field(default_factory=dict)
    #: The same vectors serialised, for the legacy inline column. Only filled
    #: when there is no store to write to, so the common path never pays for
    #: both representations.
    blobs: dict[tuple, bytes] = field(default_factory=dict)
    passages: list["Passage"] = field(default_factory=list)
    prepared_passages: list["PreparedPassageRecord"] | None = None
    source_sha256: str = ""
    retrieval_policy: "PassagePolicy | None" = None
    retrieval_projection: "PreparedProjection | None" = None


@dataclass
class _EmbedOnly:
    """A structurally current file that only needs its ranker vectors populated.

    When ``ken install . --embed`` runs on a project whose structural index and
    retrieval passages are already up to date, we read the stored symbol and
    intent texts straight from SQLite and write only the missing vectors — no
    re-parsing, no passage re-extraction, and no retrieval projection rebuild.
    """

    file_id: int
    rel: str
    language: str | None
    order: int
    symbol_ids: list[int] = field(default_factory=list)
    intent_ids: list[int] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    slots: list[tuple] = field(default_factory=list)
    vecs: dict[tuple, "np.ndarray"] = field(default_factory=dict)
    blobs: dict[tuple, bytes] = field(default_factory=dict)


def index_files(
    conn: sqlite3.Connection,
    project_root: Path,
    rels: Iterable[Path],
    *,
    max_file_bytes: int = 1024 * 1024,
    on_progress=None,
    embedder: "Embedder | None" = None,
    retrieval_policy: "PassagePolicy | None" = None,
    retrieval_profile: "RetrievalProfile | None" = None,
    retrieval_encoders: "Mapping[str, Encoder] | None" = None,
) -> IndexStats:
    """Index every relative path in *rels* into *conn*.

    *on_progress* is `(rel: str, status: str) -> None`.  `status` is one
    of ``"indexed"`` / ``"unchanged"`` / ``"skipped:<reason>"``.  Used by
    `ken install` to print a verbose log; the daemon path passes a
    quieter callback (or None).
    """
    stats = IndexStats()
    t0 = time.monotonic()
    todo = list(rels)
    from ken.retrieval.indexing import ProjectionIndexer
    projection = (ProjectionIndexer(conn, retrieval_profile, encoders=retrieval_encoders)
        if retrieval_profile is not None else
        ProjectionIndexer.for_active(conn, encoders=retrieval_encoders) if retrieval_policy is None else None)
    if projection is not None:
        retrieval_policy = projection.policy
    # Derived from the project directory name alone, so it is the same value at
    # index time and at query time — which is what makes it safe to bake into
    # the stored postings instead of recomputing it on every rank.
    stopwords = project_stopwords(project_root)
    # An index that predates the posting list (or was built by a different
    # tokeniser) needs a full sweep, because every file will hash as unchanged
    # and the incremental path will never run. A brand-new database does not:
    # its postings are written as the rows are.
    from ken.db import get_meta

    needs_token_rebuild = (
        get_meta(conn, "name_token_version") != str(NAME_TOKEN_VERSION)
        and conn.execute("SELECT 1 FROM ci_files LIMIT 1").fetchone() is not None
    )
    pool = _open_pool(_worker_count(len(todo)))
    stores = _open_stores(conn, project_root, embedder)
    cached_states = _preload_file_states(conn) if todo else {}
    now_ns = time.time_ns()
    postings_acc: dict[str, object] | None = None
    disabled_fks_for_bulk = False
    tuned_bulk_pragmas = False
    if len(todo) >= _PARALLEL_MIN_FILES and not conn.in_transaction:
        try:
            conn.execute("PRAGMA cache_size = -131072")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA threads = 8")
            tuned_bulk_pragmas = True
            empty_postings = (
                conn.execute("SELECT 1 FROM ci_term_postings LIMIT 1").fetchone() is None
                and conn.execute("SELECT 1 FROM ci_passage_terms LIMIT 1").fetchone() is None
            )
            if empty_postings:
                postings_acc = {}
                # Every file_id/symbol_id/passage_id inserted on this bulk initial load
                # comes directly from INSERT ... RETURNING id within the same transaction,
                # so skipping per-row FK probes is exact and restored in finally:.
                fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
                if fk_row and int(fk_row[0]) == 1:
                    conn.execute("PRAGMA foreign_keys = OFF")
                    disabled_fks_for_bulk = True
        except sqlite3.OperationalError:
            pass
    chunk_files = 256 if len(todo) >= 512 else _EMBED_CHUNK_FILES
    chunks = [todo[start : start + chunk_files] for start in range(0, len(todo), chunk_files)]
    use_pipeline = pool is not None and len(chunks) > 1 and projection is None
    try:
        next_sub: _SubmittedChunk | None = None
        if use_pipeline:
            next_sub = _submit_chunk(
                conn, project_root, chunks[0], max_file_bytes, embedder, stats,
                pool, stopwords, retrieval_policy,
                require_projection_vectors=False,
                cached_states=cached_states,
                now_ns=now_ns,
            )
        for ci, chunk in enumerate(chunks):
            if use_pipeline:
                assert next_sub is not None
                cur_sub = next_sub
                # Submit next chunk BEFORE collecting/writing the current chunk so worker
                # processes stay saturated during tail stragglers and SQLite writes.
                if ci + 1 < len(chunks):
                    next_sub = _submit_chunk(
                        conn, project_root, chunks[ci + 1], max_file_bytes, embedder, stats,
                        pool, stopwords, retrieval_policy,
                        require_projection_vectors=False,
                        cached_states=cached_states,
                        now_ns=now_ns,
                    )
                else:
                    next_sub = None
                pending = _finish_chunk(cur_sub, embedder, stats)
                events = cur_sub.events
                embed_only = cur_sub.embed_only
            else:
                events = []
                embed_only = []
                pending = _prepare_chunk(
                    conn, project_root, chunk, max_file_bytes, embedder, stats,
                    events, pool, stopwords, retrieval_policy,
                    embed_only=embed_only,
                    require_projection_vectors=projection is not None,
                    cached_states=cached_states,
                    now_ns=now_ns,
                )
            _embed_pending(pending, embedder, stores, embed_only=embed_only)
            if projection is not None and pending:
                prepared = projection.prepare([item.passages for item in pending])
                for item, encoded in zip(pending, prepared, strict=True):
                    item.retrieval_projection = encoded
                    try:
                        cur_st = (project_root / item.rel).stat()
                        changed = (
                            cur_st.st_mtime_ns != item.mtime_ns
                            or cur_st.st_size != item.size_bytes
                            or (
                                cur_st.st_mtime_ns >= now_ns - _MTIME_SAFETY_NS
                                and hashlib.sha256((project_root / item.rel).read_bytes()).hexdigest() != item.source_sha256
                            )
                        )
                    except OSError:
                        changed = True
                    if changed:
                        from ken.retrieval.embedding_store import IndexVersionError
                        raise IndexVersionError("source changed while encoding; retry indexing")
            if embed_only:
                _write_embed_only(conn, embed_only, stats, events, stores)
            _write_pending(conn, pending, stats, events, stores, postings_acc=postings_acc)
            if stores is not None:
                # Once per chunk rather than once per file: 128-256 files' worth of
                # vectors per fsync instead of 65 907 of them on a kernel-sized
                # install.
                for store in stores.by_space.values():
                    store.flush()
            if on_progress:
                # Sorted by position in the chunk, so the log reads in the same
                # order the files were walked. Skips are decided before the
                # writes happen, so without this they would all print first.
                for _order, rel_posix, status in sorted(events):
                    on_progress(rel_posix, status)
        if postings_acc:
            from ken.retrieval.storage import flush_bulk_term_postings
            from ken.vectors import immediate

            with immediate(conn):
                flush_bulk_term_postings(conn, postings_acc, segment_id=0)
    finally:
        if disabled_fks_for_bulk:
            conn.execute("PRAGMA foreign_keys = ON")
        if tuned_bulk_pragmas:
            try:
                conn.execute("PRAGMA cache_size = -16384")
            except sqlite3.OperationalError:
                pass
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        if stores is not None:
            stores.close()

    stats.elapsed_s = time.monotonic() - t0
    if stats.parsed or stats.skipped_no_lang:
        _resolve_internal_imports(conn, project_root)
    if needs_token_rebuild:
        rebuild_name_tokens(conn, project_root)
    else:
        # Stamp last: the ranker reads this to decide whether the posting list
        # can be trusted, and a half-written index must not claim it can.
        from ken.db import set_meta

        set_meta(conn, "name_token_version", str(NAME_TOKEN_VERSION))
    return stats


def rebuild_name_tokens(conn: sqlite3.Connection, project_root: Path) -> int:
    """Rebuild `ci_name_tokens` from the rows already in the index.

    Needed because the incremental path cannot cover the upgrade case: on an
    existing index every file hashes as unchanged, so no write path runs and no
    posting is ever emitted — yet the stamp would go on and the ranker would
    trust an empty posting list. That failure is silent, which is the worst kind,
    so the upgrade gets its own explicit sweep.

    Reads names out of SQLite only: no file I/O, no parsing, no embedding. On a
    771 563-symbol index this is the ~11 s that used to be paid on *every* query,
    paid once.
    """
    from ken.db import set_meta

    stopwords = project_stopwords(project_root)
    with conn:
        conn.execute("DELETE FROM ci_name_tokens")
        # Staging table first, then one ordered INSERT..SELECT. `ci_name_tokens`
        # is WITHOUT ROWID, so its primary key *is* its storage: inserting 3.4M
        # postings in token order means random B-tree pages, and on a 4 GB
        # database that is a disk read per row. Measured: still unfinished after
        # ten minutes at 17% CPU, pure I/O wait. Feeding them pre-sorted turns
        # every insert into an append at the right edge of the tree, and letting
        # SQLite do the sort keeps peak memory flat instead of holding 3.4M
        # Python tuples.
        conn.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _tok_stage "
            "(token TEXT, kind INTEGER, row_id INTEGER)"
        )
        conn.execute("DELETE FROM _tok_stage")

        rows = conn.execute("SELECT id, path FROM ci_files").fetchall()
        conn.executemany(
            "INSERT INTO _tok_stage(token, kind, row_id) VALUES (?, ?, ?)",
            (
                (token, KIND_FILE, int(r["id"]))
                for r in rows
                for token in file_tokens(r["path"], extra_stopwords=stopwords)
            ),
        )
        written = len(rows)

        srows = conn.execute("SELECT id, kind, qualname, name FROM ci_symbols").fetchall()
        conn.executemany(
            "INSERT INTO _tok_stage(token, kind, row_id) VALUES (?, ?, ?)",
            (
                (token, KIND_SYMBOL, int(r["id"]))
                for r in srows
                for token in symbol_tokens(
                    str(r["kind"] or ""), r["qualname"], str(r["name"]),
                    extra_stopwords=stopwords,
                )
            ),
        )
        written += len(srows)

        conn.execute(
            "INSERT OR IGNORE INTO ci_name_tokens(token, kind, row_id) "
            "SELECT token, kind, row_id FROM _tok_stage ORDER BY kind, token, row_id"
        )
        conn.execute("DROP TABLE _tok_stage")
        set_meta(conn, "name_token_version", str(NAME_TOKEN_VERSION))
    return written


def _open_pool(workers: int):
    """A parser pool, or ``None`` if we are staying serial.

    Returning ``None`` rather than raising on failure is deliberate: a sandbox
    that forbids process creation should index a little slower, not fail.
    """
    if workers <= 0:
        return None
    try:
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor

        return ProcessPoolExecutor(
            max_workers=workers, mp_context=multiprocessing.get_context("spawn")
        )
    except Exception:  # pragma: no cover - depends on the host's sandbox
        return None


def _parse_all(jobs: list[tuple[str, str, bytes]], pool) -> list:
    """Parse *jobs* through *pool*, falling back to serial if it breaks.

    A pool that dies mid-run (OOM-killed worker, a host that kills children)
    must not take the install with it, so the whole batch is simply redone in
    this process. Redoing is safe because parsing has no side effects.
    """
    if pool is None or not jobs:
        return [_parse_job(job) for job in jobs]
    try:
        return list(pool.map(_parse_job, jobs, chunksize=8))
    except Exception:
        return [_parse_job(job) for job in jobs]


def _parse_and_prepare_batch(batch: list[tuple[str, str, bytes, int | None, bool]]) -> list:
    return [_parse_and_prepare_job(job) for job in batch]


def _plain_prepare_batch(batch: list[tuple[str, bytes, int, bool]]) -> list:
    return [_plain_prepare_job(job) for job in batch]


def _parse_and_prepare_all(jobs: list[tuple[str, str, bytes, int | None, bool]], pool) -> list:
    if pool is None or not jobs:
        return [_parse_and_prepare_job(job) for job in jobs]
    try:
        return list(pool.map(_parse_and_prepare_job, jobs, chunksize=8))
    except Exception:
        return [_parse_and_prepare_job(job) for job in jobs]


def _prepare_plain_all(jobs: list[tuple[str, bytes, int, bool]], pool) -> list:
    if pool is None or len(jobs) < 8:
        return [_plain_prepare_job(job) for job in jobs]
    try:
        return list(pool.map(_plain_prepare_job, jobs, chunksize=8))
    except Exception:
        return [_plain_prepare_job(job) for job in jobs]


@dataclass
class _SubmittedChunk:
    pending: list[_Pending]
    events: list[tuple[int, str, str]]
    embed_only: list[_EmbedOnly]
    plain_jobs: list[tuple[str, bytes, int, bool]]
    plain_awaiting: list[_Pending]
    plain_futures: list[object] | None
    jobs: list[tuple[str, str, bytes, int | None, bool]]
    awaiting: list[_Pending]
    job_futures: list[object] | None
    retrieval_policy: "PassagePolicy"


def _submit_chunk(
    conn: sqlite3.Connection,
    project_root: Path,
    chunk: list[Path],
    max_file_bytes: int,
    embedder: "Embedder | None",
    stats: IndexStats,
    pool=None,
    stopwords: set[str] | None = None,
    retrieval_policy: "PassagePolicy | None" = None,
    *,
    require_projection_vectors: bool = False,
    cached_states: Mapping[str, _CachedFileState] | None = None,
    now_ns: int | None = None,
) -> _SubmittedChunk:
    """Scan *chunk* and dispatch worker batches asynchronously (non-blocking when *pool* is set)."""
    from ken.embedder import embed_file_text, embed_intent_text
    from ken.parsers.types import ParsedFile
    from ken.retrieval.passages import (
        EXTRACTOR_VERSION,
        PassagePolicy,
        extract_passages,
        lexical_token_count,
    )

    policy = retrieval_policy or PassagePolicy()
    expected_policy = (EXTRACTOR_VERSION, policy.tokenizer_version, policy.max_tokens)
    use_worker_passages = policy.count_tokens is lexical_token_count
    lexical_max_tokens = policy.max_tokens if use_worker_passages else None
    need_embedding = embedder is not None
    safe_mtime_cutoff = (now_ns if now_ns is not None else time.time_ns()) - _MTIME_SAFETY_NS

    events: list[tuple[int, str, str]] = []
    embed_only: list[_EmbedOnly] = []
    pending: list[_Pending] = []
    jobs: list[tuple[str, str, bytes, int | None, bool]] = []
    awaiting: list[_Pending] = []
    plain_jobs: list[tuple[str, bytes, int, bool]] = []
    plain_awaiting: list[_Pending] = []

    for order, rel in enumerate(chunk):
        stats.visited += 1
        rel_posix = rel.as_posix()
        abs_path = project_root / rel
        try:
            st = abs_path.stat()
        except OSError:
            stats.skipped_io_error += 1
            events.append((order, rel_posix, "skipped:io_error"))
            continue
        if st.st_size > max_file_bytes:
            stats.skipped_too_large += 1
            events.append((order, rel_posix, "skipped:too_large"))
            continue

        cached = cached_states.get(rel_posix) if cached_states is not None else None
        is_new = cached_states is not None and cached is None
        if (
            cached is not None
            and st.st_mtime_ns == cached.mtime
            and st.st_mtime_ns < safe_mtime_cutoff
            and cached.parser_version == PARSER_VERSION
            and (cached.ext_ver, cached.tok_ver, cached.max_tok) == expected_policy
            and (not need_embedding or cached.has_emb)
        ):
            stats.unchanged += 1
            events.append((order, rel_posix, "unchanged"))
            continue

        lang_match = detect_language(rel)
        if lang_match is None:
            try:
                data = abs_path.read_bytes()
            except OSError:
                stats.skipped_io_error += 1
                events.append((order, rel_posix, "skipped:io_error"))
                continue
            if _is_binary_bytes(data):
                stats.skipped_binary += 1
                events.append((order, rel_posix, "skipped:binary"))
                continue
            content_hash = _hash(data)
            state, file_row = _file_index_state(
                conn,
                rel_posix,
                content_hash,
                need_embedding=need_embedding,
                retrieval_policy=retrieval_policy,
                require_projection_vectors=require_projection_vectors,
                cached=cached,
            )
            if state == "unchanged":
                stats.unchanged += 1
                events.append((order, rel_posix, "unchanged"))
                continue
            if state == "embed_only" and file_row is not None:
                embed_only.append(_build_embed_only(conn, file_row, rel_posix, order))
                continue

            if lexical_max_tokens is not None and pool is not None:
                plain_jobs.append((rel_posix, data, lexical_max_tokens, require_projection_vectors))
                plain_awaiting.append(
                    _Pending(
                        rel=rel_posix,
                        language=None,
                        content_hash=content_hash,
                        mtime_ns=st.st_mtime_ns,
                        size_bytes=st.st_size,
                        is_new=is_new,
                        stopwords=stopwords or set(),
                        order=order,
                        retrieval_policy=retrieval_policy,
                    )
                )
                continue

            intent_texts = _plain_text_intents(rel_posix, data)
            item = _Pending(
                rel=rel_posix,
                language=None,
                content_hash=content_hash,
                mtime_ns=st.st_mtime_ns,
                size_bytes=st.st_size,
                is_new=is_new,
                stopwords=stopwords or set(),
                order=order,
                intent_texts=intent_texts,
                passages=extract_passages(data, ParsedFile(), path=rel_posix, policy=retrieval_policy),
                source_sha256=hashlib.sha256(data).hexdigest(),
                retrieval_policy=retrieval_policy,
            )
            del data
            if embedder is not None:
                stem = Path(rel_posix).stem
                item.texts.append(embed_file_text(None, stem, intent_texts[:1]))
                item.slots.append(("file",))
                for i, text in enumerate(intent_texts):
                    item.texts.append(embed_intent_text("plain_text", text))
                    item.slots.append(("plain_intent", i))
            pending.append(item)
            continue

        try:
            data = abs_path.read_bytes()
        except OSError:
            stats.skipped_io_error += 1
            events.append((order, rel_posix, "skipped:io_error"))
            continue

        language, _parser_fn = detect_language(rel, source=data)
        content_hash = _hash(data)
        state, file_row = _file_index_state(
            conn,
            rel_posix,
            content_hash,
            need_embedding=need_embedding,
            retrieval_policy=retrieval_policy,
            require_projection_vectors=require_projection_vectors,
            cached=cached,
        )
        if state == "unchanged":
            stats.unchanged += 1
            events.append((order, rel_posix, "unchanged"))
            continue
        if (
            state == "embed_only"
            and file_row is not None
            and file_row["language"] == language
        ):
            embed_only.append(_build_embed_only(conn, file_row, rel_posix, order))
            continue

        jobs.append((language, rel_posix, data, lexical_max_tokens, require_projection_vectors))
        awaiting.append(
            _Pending(
                rel=rel_posix,
                language=language,
                content_hash=content_hash,
                mtime_ns=st.st_mtime_ns,
                size_bytes=st.st_size,
                is_new=is_new,
                stopwords=stopwords or set(),
                order=order,
                retrieval_policy=retrieval_policy,
            )
        )

    plain_futures: list[object] | None = None
    if pool is not None and len(plain_jobs) >= 8:
        try:
            plain_futures = [
                pool.submit(_plain_prepare_batch, plain_jobs[i : i + 8])
                for i in range(0, len(plain_jobs), 8)
            ]
        except Exception:
            plain_futures = None

    job_futures: list[object] | None = None
    if pool is not None and jobs:
        try:
            job_futures = [
                pool.submit(_parse_and_prepare_batch, jobs[i : i + 8])
                for i in range(0, len(jobs), 8)
            ]
        except Exception:
            job_futures = None

    return _SubmittedChunk(
        pending=pending,
        events=events,
        embed_only=embed_only,
        plain_jobs=plain_jobs,
        plain_awaiting=plain_awaiting,
        plain_futures=plain_futures,
        jobs=jobs,
        awaiting=awaiting,
        job_futures=job_futures,
        retrieval_policy=policy,
    )


def _finish_chunk(
    sub: _SubmittedChunk,
    embedder: "Embedder | None",
    stats: IndexStats,
) -> list[_Pending]:
    """Collect worker results from *sub* with serial fallback on pool failure."""
    from ken.embedder import embed_file_text, embed_intent_text, embed_symbol_text
    from ken.retrieval.passages import extract_passages

    pending = sub.pending
    events = sub.events

    if sub.plain_awaiting:
        plain_results: list | None = None
        if sub.plain_futures is not None:
            try:
                plain_results = []
                for fut in sub.plain_futures:
                    plain_results.extend(fut.result())
            except Exception:
                plain_results = None
        if plain_results is None:
            plain_results = [_plain_prepare_job(job) for job in sub.plain_jobs]
        for item, res in zip(sub.plain_awaiting, plain_results):
            intent_texts, source_sha256, passages, prepared = res
            item.intent_texts = intent_texts
            item.source_sha256 = source_sha256
            item.passages = passages or []
            item.prepared_passages = prepared
            if embedder is not None:
                stem = Path(item.rel).stem
                item.texts.append(embed_file_text(None, stem, intent_texts[:1]))
                item.slots.append(("file",))
                for i, text in enumerate(intent_texts):
                    item.texts.append(embed_intent_text("plain_text", text))
                    item.slots.append(("plain_intent", i))
            pending.append(item)

    if not sub.awaiting:
        return pending

    parse_results: list | None = None
    if sub.job_futures is not None:
        try:
            parse_results = []
            for fut in sub.job_futures:
                parse_results.extend(fut.result())
        except Exception:
            parse_results = None
    if parse_results is None:
        parse_results = [_parse_and_prepare_job(job) for job in sub.jobs]

    for item, result, job in zip(sub.awaiting, parse_results, sub.jobs):
        if result is None:
            stats.skipped_io_error += 1
            events.append((item.order, item.rel, "skipped:parse_error"))
            continue
        parsed, source_sha256, passages, prepared = result
        item.parsed = parsed
        item.source_sha256 = source_sha256
        if prepared is not None:
            item.passages = passages or []
            item.prepared_passages = prepared
        else:
            item.passages = extract_passages(
                job[2], parsed, path=item.rel,
                language=item.language or "text", policy=sub.retrieval_policy,
            )
        if embedder is not None:
            for i, s in enumerate(parsed.symbols):
                item.texts.append(embed_symbol_text(s.kind, s.name, s.docstring))
                item.slots.append(("symbol", i))
                if s.docstring:
                    item.texts.append(
                        embed_intent_text("symbol_docstring", s.docstring)
                    )
                    item.slots.append(("symbol_doc", i))
            stem = Path(item.rel).stem
            top_names = [s.name for s in parsed.symbols[:8]]
            item.texts.append(embed_file_text(item.language, stem, top_names))
            item.slots.append(("file",))
            if parsed.docstring:
                item.texts.append(
                    embed_intent_text("module_docstring", parsed.docstring)
                )
                item.slots.append(("module_doc",))
        pending.append(item)
    return pending


def _prepare_chunk(
    conn: sqlite3.Connection,
    project_root: Path,
    chunk: list[Path],
    max_file_bytes: int,
    embedder: "Embedder | None",
    stats: IndexStats,
    events: list[tuple[int, str, str]],
    pool=None,
    stopwords: set[str] | None = None,
    retrieval_policy: "PassagePolicy | None" = None,
    *,
    embed_only: list[_EmbedOnly] | None = None,
    require_projection_vectors: bool = False,
    cached_states: Mapping[str, _CachedFileState] | None = None,
    now_ns: int | None = None,
) -> list[_Pending]:
    """Read, hash and parse every file in *chunk*; collect the texts to embed.

    Nothing is written and nothing is embedded here. File bytes are dropped as
    soon as the parser has consumed them, so what survives into the chunk is
    parse results and short strings.

    The cheap-and-serial part (stat, read, hash, the unchanged check) stays in
    this process on purpose: it is under a tenth of a second for the whole
    chunk, and doing it here is what lets an unchanged file be skipped *before*
    its bytes are shipped to a worker. Only parsing crosses the process
    boundary.
    """
    sub = _submit_chunk(
        conn,
        project_root,
        chunk,
        max_file_bytes,
        embedder,
        stats,
        pool,
        stopwords,
        retrieval_policy,
        require_projection_vectors=require_projection_vectors,
        cached_states=cached_states,
        now_ns=now_ns,
    )
    pending = _finish_chunk(sub, embedder, stats)
    events.extend(sub.events)
    if embed_only is not None:
        embed_only.extend(sub.embed_only)
    return pending


def _embed_pending(
    pending: list[_Pending],
    embedder: "Embedder | None",
    stores: "_Stores | None" = None,
    *,
    embed_only: list[_EmbedOnly] | None = None,
) -> None:
    """One embedder call for the whole chunk, then hand the vectors back out.

    This is the entire point of chunking. Splitting the batch by file would
    give identical vectors — every backend encodes each text independently —
    at eight times the cost.
    """
    if embedder is None:
        return
    items: list[_Pending | _EmbedOnly] = [*pending, *(embed_only or ())]
    flat = [t for item in items for t in item.texts]
    if not flat:
        return
    from ken.embedder import vec_to_blob

    vecs = embedder.embed_passages(flat)
    pos = 0
    for item in items:
        for slot in item.slots:
            if stores is not None:
                item.vecs[slot] = vecs[pos]
            else:
                item.blobs[slot] = vec_to_blob(vecs[pos])
            pos += 1
        item.texts = []


def _write_embed_only(
    conn: sqlite3.Connection,
    items: list[_EmbedOnly],
    stats: IndexStats,
    events: list[tuple[int, str, str]],
    stores: "_Stores | None" = None,
) -> None:
    """Persist freshly computed vectors for structurally unchanged files in one transaction."""
    from ken.vectors import immediate

    if not items:
        return
    with immediate(conn):
        if stores is not None:
            file_vecs = [item.vecs.get(("file",)) for item in items]
            file_slots = _store_vectors(conn, stores, "ci_files", file_vecs)
            conn.executemany(
                "UPDATE ci_files SET embedding = NULL, vec_slot = ? WHERE id = ?",
                [
                    (slot, item.file_id)
                    for item, slot in zip(items, file_slots, strict=True)
                    if slot is not None
                ],
            )
            sym_ids: list[int] = []
            sym_vecs: list = []
            intent_ids: list[int] = []
            intent_vecs: list = []
            for item in items:
                for i, sym_id in enumerate(item.symbol_ids):
                    sym_ids.append(sym_id)
                    sym_vecs.append(item.vecs.get(("symbol", i)))
                for i, intent_id in enumerate(item.intent_ids):
                    intent_ids.append(intent_id)
                    intent_vecs.append(item.vecs.get(("intent", i)))
            if sym_ids:
                sym_slots = _store_vectors(conn, stores, "ci_symbols", sym_vecs)
                conn.executemany(
                    "UPDATE ci_symbols SET embedding = NULL, vec_slot = ? WHERE id = ?",
                    [
                        (slot, sym_id)
                        for sym_id, slot in zip(sym_ids, sym_slots, strict=True)
                        if slot is not None
                    ],
                )
            if intent_ids:
                intent_slots = _store_vectors(
                    conn, stores, "ci_intent_sources", intent_vecs
                )
                conn.executemany(
                    "UPDATE ci_intent_sources SET embedding = NULL, vec_slot = ? WHERE id = ?",
                    [
                        (slot, intent_id)
                        for intent_id, slot in zip(
                            intent_ids, intent_slots, strict=True
                        )
                        if slot is not None
                    ],
                )
        else:
            conn.executemany(
                "UPDATE ci_files SET embedding = ? WHERE id = ?",
                [
                    (item.blobs[("file",)], item.file_id)
                    for item in items
                    if ("file",) in item.blobs
                ],
            )
            sym_rows = [
                (item.blobs[("symbol", i)], sym_id)
                for item in items
                for i, sym_id in enumerate(item.symbol_ids)
                if ("symbol", i) in item.blobs
            ]
            if sym_rows:
                conn.executemany(
                    "UPDATE ci_symbols SET embedding = ? WHERE id = ?", sym_rows
                )
            intent_rows = [
                (item.blobs[("intent", i)], intent_id)
                for item in items
                for i, intent_id in enumerate(item.intent_ids)
                if ("intent", i) in item.blobs
            ]
            if intent_rows:
                conn.executemany(
                    "UPDATE ci_intent_sources SET embedding = ? WHERE id = ?",
                    intent_rows,
                )

    for item in items:
        if item.language is None:
            stats.skipped_no_lang += 1
            events.append((item.order, item.rel, "indexed:noparse"))
        else:
            stats.parsed += 1
            stats.symbols += len(item.symbol_ids)
            events.append((item.order, item.rel, "indexed"))


def _file_index_state(
    conn: sqlite3.Connection,
    rel: str,
    content_hash: bytes,
    *,
    need_embedding: bool,
    retrieval_policy: "PassagePolicy | None" = None,
    require_projection_vectors: bool = False,
    cached: _CachedFileState | None = None,
) -> tuple[str, sqlite3.Row | Mapping[str, object] | None]:
    """Classify *rel* as ``'unchanged'``, ``'embed_only'``, or ``'reindex'``."""
    from ken.retrieval.passages import EXTRACTOR_VERSION, PassagePolicy

    policy = retrieval_policy or PassagePolicy()
    expected_policy = (EXTRACTOR_VERSION, policy.tokenizer_version, policy.max_tokens)

    if cached is not None:
        if cached.content_hash != content_hash or cached.parser_version != PARSER_VERSION:
            return "reindex", None
        if (cached.ext_ver, cached.tok_ver, cached.max_tok) != expected_policy:
            return "reindex", None
        if not need_embedding or cached.has_emb:
            return "unchanged", None
        file_id = cached.id
        file_row: sqlite3.Row | Mapping[str, object] = {
            "id": cached.id,
            "language": cached.language,
        }
    else:
        row = conn.execute(
            "SELECT id, language, content_hash, parser_version, "
            "       (embedding IS NOT NULL OR vec_slot IS NOT NULL) AS has_emb "
            "FROM ci_files WHERE path = ?",
            (rel,),
        ).fetchone()
        if not row:
            return "reindex", None
        if row["content_hash"] != content_hash or row["parser_version"] != PARSER_VERSION:
            return "reindex", None
        projection = conn.execute(
            "SELECT extractor_version, tokenizer_version, max_tokens "
            "FROM ci_retrieval_files WHERE file_id = ?",
            (row["id"],),
        ).fetchone()
        if projection is None or tuple(projection) != expected_policy:
            return "reindex", None
        if not need_embedding or row["has_emb"]:
            return "unchanged", None
        file_id = int(row["id"])
        file_row = row

    if require_projection_vectors:
        missing_proj = conn.execute(
            "SELECT 1 FROM ci_passages p WHERE p.file_id = ? AND ("
            "  SELECT COUNT(*) FROM ci_passage_vectors v WHERE v.passage_id = p.id"
            ") < 2 LIMIT 1",
            (file_id,),
        ).fetchone()
        if missing_proj is not None:
            return "reindex", None
    return "embed_only", file_row


def _build_embed_only(
    conn: sqlite3.Connection,
    file_row: sqlite3.Row,
    rel_posix: str,
    order: int,
) -> _EmbedOnly:
    from ken.embedder import embed_file_text, embed_intent_text, embed_symbol_text

    file_id = int(file_row["id"])
    language = file_row["language"]
    item = _EmbedOnly(file_id=file_id, rel=rel_posix, language=language, order=order)
    stem = Path(rel_posix).stem

    if language is None:
        intents = conn.execute(
            "SELECT id, source_kind, text FROM ci_intent_sources "
            "WHERE file_id = ? ORDER BY id",
            (file_id,),
        ).fetchall()
        intent_texts = [str(r["text"]) for r in intents]
        item.texts.append(embed_file_text(None, stem, intent_texts[:1]))
        item.slots.append(("file",))
        for i, row in enumerate(intents):
            item.intent_ids.append(int(row["id"]))
            item.texts.append(embed_intent_text(str(row["source_kind"]), str(row["text"])))
            item.slots.append(("intent", i))
        return item

    symbols = conn.execute(
        "SELECT id, kind, name, docstring FROM ci_symbols "
        "WHERE file_id = ? ORDER BY line_start, -line_end, id",
        (file_id,),
    ).fetchall()
    for i, s in enumerate(symbols):
        item.symbol_ids.append(int(s["id"]))
        item.texts.append(embed_symbol_text(str(s["kind"]), str(s["name"]), s["docstring"]))
        item.slots.append(("symbol", i))
    top_names = [str(s["name"]) for s in symbols[:8]]
    item.texts.append(embed_file_text(str(language), stem, top_names))
    item.slots.append(("file",))

    intents = conn.execute(
        "SELECT id, source_kind, text FROM ci_intent_sources "
        "WHERE file_id = ? ORDER BY id",
        (file_id,),
    ).fetchall()
    for i, row in enumerate(intents):
        item.intent_ids.append(int(row["id"]))
        item.texts.append(embed_intent_text(str(row["source_kind"]), str(row["text"])))
        item.slots.append(("intent", i))
    return item


def _write_pending(
    conn: sqlite3.Connection,
    pending: list[_Pending],
    stats: IndexStats,
    events: list[tuple[int, str, str]],
    stores: "_Stores | None" = None,
    *,
    postings_acc: dict | None = None,
) -> None:
    """Persist one chunk atomically in a single ``BEGIN IMMEDIATE`` transaction."""
    if not pending:
        return
    from ken.vectors import immediate

    with immediate(conn):
        for item in pending:
            if item.language is None:
                _write_plain(conn, item, stores, postings_acc=postings_acc)
                stats.skipped_no_lang += 1
                events.append((item.order, item.rel, "indexed:noparse"))
            else:
                _write_parsed(conn, item, stores, postings_acc=postings_acc)
                stats.parsed += 1
                stats.symbols += len(item.parsed.symbols)
                stats.imports += len(item.parsed.imports)
                events.append((item.order, item.rel, "indexed"))


class _Stores:
    """The three vector spaces, opened once per `index_files` call.

    Held together so the write helpers take one argument instead of three, and
    so a failure to open any of them degrades the whole call to the legacy
    inline-BLOB path rather than leaving a half-converted index.
    """

    def __init__(self, conn: sqlite3.Connection, project_root: Path, dim: int,
                 model: str | None):
        from ken.vectors import SPACES, VectorStore

        self.by_space = {
            space: VectorStore(project_root, space, dim=dim, model=model)
            for space in SPACES
        }

    def __getitem__(self, space: str):
        return self.by_space[space]

    def close(self) -> None:
        for store in self.by_space.values():
            store.close()


def _open_stores(
    conn: sqlite3.Connection, project_root: Path, embedder: "Embedder | None"
) -> "_Stores | None":
    """Open the vector spaces, or return None to keep writing inline BLOBs.

    Returning None rather than raising is the same contract the parser pool
    follows: an environment that cannot host the store should index a little
    slower, not fail. The dual-read path in the ranker is what makes that safe.
    """
    if embedder is None:
        return None
    try:
        from ken.embedder import active_model

        return _Stores(conn, project_root, int(embedder.dim), active_model())
    except Exception:
        logger.warning("vector store unavailable; writing inline embeddings", exc_info=True)
        return None


def _take_slots(
    conn: sqlite3.Connection, space: str, count: int
) -> list[int]:
    from ken.vectors import allocate

    return allocate(conn, space, count)


def _reuse_or_allocate_file_slot(conn: sqlite3.Connection, file_id: int) -> int:
    """A file row is UPSERTed, never deleted, so its slot survives a re-index.

    Reusing it keeps an edited file from consuming a fresh slot on every save —
    the churn that would otherwise make the store grow without bound while the
    live row count stayed flat.
    """
    row = conn.execute("SELECT vec_slot FROM ci_files WHERE id = ?", (file_id,)).fetchone()
    if row is not None and row["vec_slot"] is not None:
        return int(row["vec_slot"])
    return _take_slots(conn, "ci_files", 1)[0]


def _write_plain(
    conn: sqlite3.Connection,
    item: _Pending,
    stores: "_Stores | None" = None,
    *,
    postings_acc: dict | None = None,
) -> None:
    from ken.vectors import immediate

    with immediate(conn):
        file_id = _upsert_file_row(
            conn,
            item.rel,
            language=None,
            content_hash=item.content_hash,
            mtime_ns=item.mtime_ns,
            symbol_count=0,
            embedding=None if stores else item.blobs.get(("file",)),
        )
        _write_file_tokens(conn, file_id, item.rel, item.stopwords, known_new=item.is_new)
        if not item.is_new:
            # These fire the slot-freeing triggers, so allocation below can reuse
            # what this file gave back instead of growing the store on every edit.
            conn.execute("DELETE FROM ci_symbols WHERE file_id = ?", (file_id,))
            conn.execute("DELETE FROM ci_imports WHERE from_file_id = ?", (file_id,))
            conn.execute("DELETE FROM ci_intent_sources WHERE file_id = ?", (file_id,))
        _store_file_vector(conn, stores, file_id, item, known_new=item.is_new)

        intents = list(enumerate(item.intent_texts or ()))
        if intents:
            intent_slots = _store_vectors(
                conn, stores, "ci_intent_sources",
                [item.vecs.get(("plain_intent", i)) for i, _ in intents],
            )
            now_ms = int(time.time() * 1000)
            conn.executemany(
                "INSERT INTO ci_intent_sources(file_id, source_kind, text, embedding, vec_slot, weight, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        file_id,
                        "plain_text",
                        intent_text,
                        None if stores else item.blobs.get(("plain_intent", i)),
                        intent_slots[pos],
                        0.55,
                        now_ms,
                    )
                    for pos, (i, intent_text) in enumerate(intents)
                ],
            )
        _write_retrieval(conn, file_id, item, symbols_by_key={}, postings_acc=postings_acc)


def _write_parsed(
    conn: sqlite3.Connection,
    item: _Pending,
    stores: "_Stores | None" = None,
    *,
    postings_acc: dict | None = None,
) -> None:
    from ken.vectors import immediate

    parsed = item.parsed
    with immediate(conn):
        file_id = _upsert_file_row(
            conn,
            item.rel,
            language=item.language,
            content_hash=item.content_hash,
            mtime_ns=item.mtime_ns,
            symbol_count=len(parsed.symbols),
            embedding=None if stores else item.blobs.get(("file",)),
        )
        _write_file_tokens(conn, file_id, item.rel, item.stopwords, known_new=item.is_new)
        if not item.is_new:
            # Wipe and re-insert symbols/imports for this file. Cheap:
            # CASCADE drops references too, and the file's symbols are
            # bounded. The deletes also return this file's vector slots to the free
            # list via trigger, which is what keeps a re-indexed file reusing its own
            # slots rather than consuming fresh ones on every save.
            conn.execute("DELETE FROM ci_symbols WHERE file_id = ?", (file_id,))
            conn.execute("DELETE FROM ci_imports WHERE from_file_id = ?", (file_id,))
            conn.execute("DELETE FROM ci_intent_sources WHERE file_id = ?", (file_id,))
        _store_file_vector(conn, stores, file_id, item, known_new=item.is_new)

        # Every vector this file contributes to a space is allocated and written
        # in one go: one allocation query and one write call per space per file,
        # instead of per row.
        symbol_slots = _store_vectors(
            conn, stores, "ci_symbols",
            [item.vecs.get(("symbol", i)) for i in range(len(parsed.symbols))],
        )
        intent_vecs: list = []
        if parsed.docstring:
            intent_vecs.append(item.vecs.get(("module_doc",)))
        doc_positions = [i for i, s in enumerate(parsed.symbols) if s.docstring]
        intent_vecs.extend(item.vecs.get(("symbol_doc", i)) for i in doc_positions)
        intent_slots = _store_vectors(conn, stores, "ci_intent_sources", intent_vecs)
        intent_iter = iter(intent_slots)
        now_ms = int(time.time() * 1000)

        if parsed.docstring:
            _insert_file_intent_source(
                conn,
                file_id,
                source_kind="module_docstring",
                text=parsed.docstring,
                embedding=None if stores else item.blobs.get(("module_doc",)),
                vec_slot=next(intent_iter),
            )
        symbols_by_key: dict[tuple[str, str | None, int, int], int] = {}
        if parsed.symbols:
            sym_rows = [
                (
                    file_id,
                    s.kind,
                    s.name,
                    s.qualname,
                    s.line_start,
                    s.line_end,
                    s.docstring,
                    None if stores else item.blobs.get(("symbol", i)),
                    symbol_slots[i],
                )
                for i, s in enumerate(parsed.symbols)
            ]
            chain = itertools.chain.from_iterable
            cur = conn.cursor()
            cur.row_factory = None
            sym_ids: list[int] = []
            for start in range(0, len(sym_rows), 500):
                batch = sym_rows[start : start + 500]
                sql = (
                    "INSERT INTO ci_symbols(file_id, kind, name, qualname, line_start, line_end, "
                    "docstring, embedding, vec_slot) VALUES "
                    + ",".join("(?,?,?,?,?,?,?,?,?)" for _ in range(len(batch)))
                    + " RETURNING id"
                )
                sym_ids.extend(int(r[0]) for r in cur.execute(sql, tuple(chain(batch))).fetchall())
            tok_rows: list[tuple[str, int, int]] = []
            sym_intent_rows: list[tuple] = []
            for i, (s, sym_id) in enumerate(zip(parsed.symbols, sym_ids, strict=True)):
                symbols_by_key[(s.kind, s.qualname, s.line_start, s.line_end)] = sym_id
                for tok in symbol_tokens(s.kind, s.qualname, s.name, extra_stopwords=item.stopwords):
                    tok_rows.append((tok, KIND_SYMBOL, sym_id))
                if s.docstring:
                    sym_intent_rows.append((
                        file_id,
                        sym_id,
                        "symbol_docstring",
                        s.docstring,
                        None if stores else item.blobs.get(("symbol_doc", i)),
                        next(intent_iter),
                        now_ms,
                    ))
            if tok_rows:
                tok_rows.sort()
                conn.executemany(
                    "INSERT OR IGNORE INTO ci_name_tokens(token, kind, row_id) VALUES (?, ?, ?)",
                    tok_rows,
                )
            if sym_intent_rows:
                conn.executemany(
                    "INSERT INTO ci_intent_sources(file_id, symbol_id, source_kind, text, embedding, vec_slot, weight, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1.0, ?)",
                    sym_intent_rows,
                )
        if parsed.imports:
            conn.executemany(
                "INSERT INTO ci_imports(from_file_id, to_module, line) VALUES (?, ?, ?)",
                [(file_id, imp.module, imp.line) for imp in parsed.imports],
            )
        _write_retrieval(
            conn, file_id, item, symbols_by_key=symbols_by_key, postings_acc=postings_acc
        )


def _write_retrieval(
    conn: sqlite3.Connection,
    file_id: int,
    item: _Pending,
    *,
    symbols_by_key: Mapping[tuple[str, str | None, int, int], int] | None = None,
    postings_acc: dict | None = None,
) -> None:
    from ken.retrieval import storage
    from ken.retrieval.embedding_store import reclaim_embeddings
    retired = []
    if item.retrieval_projection is not None and not item.is_new:
        retired = [row[0] for row in conn.execute("SELECT DISTINCT v.embedding_id "
            "FROM ci_passage_vectors v JOIN ci_passages p ON p.id=v.passage_id WHERE p.file_id=?", (file_id,))]
    passage_ids = storage.replace_file_passages(
        conn, file_id, item.passages,
        source_hash=item.source_sha256,
        policy=item.retrieval_policy,
        prepared=item.prepared_passages,
        known_new=item.is_new,
        symbols_by_key=symbols_by_key,
        postings_acc=postings_acc,
    )
    if item.retrieval_projection is not None:
        item.retrieval_projection.publish(conn, passage_ids)
        if retired:
            reclaim_embeddings(conn, retired)


def _store_vectors(
    conn: sqlite3.Connection,
    stores: "_Stores | None",
    space: str,
    vecs: list,
) -> list[int | None]:
    """Allocate and write one space's worth of vectors for a single file.

    Returns a slot per input position, ``None`` where there was no vector — so
    callers can pass the list straight into their INSERTs without tracking a
    second index. Positions with no vector consume no slot.
    """
    if stores is None or not vecs:
        return [None] * len(vecs)
    present = [i for i, v in enumerate(vecs) if v is not None]
    if not present:
        return [None] * len(vecs)
    slots = _take_slots(conn, space, len(present))
    import numpy as np

    stores[space].write(slots, np.stack([vecs[i] for i in present]))
    out: list[int | None] = [None] * len(vecs)
    for slot, i in zip(slots, present):
        out[i] = slot
    return out


def _store_file_vector(
    conn: sqlite3.Connection,
    stores: "_Stores | None",
    file_id: int,
    item: _Pending,
    *,
    known_new: bool = False,
) -> None:
    """The file's own vector, which reuses the row's existing slot if it has one."""
    if stores is None:
        return
    vec = item.vecs.get(("file",))
    if vec is None:
        return
    slot = (
        _take_slots(conn, "ci_files", 1)[0]
        if known_new
        else _reuse_or_allocate_file_slot(conn, file_id)
    )
    stores["ci_files"].write([slot], vec)
    conn.execute("UPDATE ci_files SET vec_slot = ? WHERE id = ?", (slot, file_id))


def _write_file_tokens(
    conn: sqlite3.Connection,
    file_id: int,
    rel: str,
    stopwords: set[str],
    *,
    known_new: bool = False,
) -> None:
    """Refresh a file's name-token postings.

    The delete is explicit here because a file row is UPSERTed, not deleted — the
    `trg_ci_files_drop_tokens` trigger only fires when the row actually goes
    away. Symbols need no such call: they are deleted and re-inserted on every
    content change, so the trigger sweeps their postings for free.
    """
    if not known_new:
        conn.execute(
            "DELETE FROM ci_name_tokens WHERE kind = ? AND row_id = ?", (KIND_FILE, file_id)
        )
    tokens = file_tokens(rel, extra_stopwords=stopwords)
    if tokens:
        conn.executemany(
            "INSERT OR IGNORE INTO ci_name_tokens(token, kind, row_id) VALUES (?, ?, ?)",
            [(t, KIND_FILE, file_id) for t in sorted(tokens)],
        )


def _write_symbol_tokens(
    conn: sqlite3.Connection,
    symbol_id: int,
    kind: str,
    qualname: str | None,
    name: str,
    stopwords: set[str],
) -> None:
    tokens = symbol_tokens(kind, qualname, name, extra_stopwords=stopwords)
    if tokens:
        conn.executemany(
            "INSERT OR IGNORE INTO ci_name_tokens(token, kind, row_id) VALUES (?, ?, ?)",
            [(t, KIND_SYMBOL, symbol_id) for t in tokens],
        )


def delete_file(conn: sqlite3.Connection, rel: str) -> bool:
    """Drop a file from the index (cascades to symbols / imports / refs).

    Returns True if a row was actually deleted.  Used by the watcher when
    a file disappears from disk.
    """
    from ken.retrieval.storage import delete_file_postings

    with conn:
        row = conn.execute("SELECT id FROM ci_files WHERE path = ?", (rel,)).fetchone()
        if row is None:
            return False
        delete_file_postings(conn, int(row[0]))
        cur = conn.execute("DELETE FROM ci_files WHERE id = ?", (int(row[0]),))
        return cur.rowcount > 0


def prune_index_files(conn: sqlite3.Connection, root: Path) -> int:
    """Remove index rows confirmed missing or excluded by current rules."""
    from ken.gitignore_filter import GitignoreMatcher

    matcher = GitignoreMatcher(root)
    count = 0
    for row in conn.execute("SELECT path FROM ci_files").fetchall():
        path = row["path"]
        if matcher.is_ignored_file(Path(path)):
            count += delete_file(conn, path)
            continue
        try:
            (root / path).lstat()
        except (FileNotFoundError, NotADirectoryError):
            count += delete_file(conn, path)
        except OSError:
            continue
    return count


def delete_path(conn: sqlite3.Connection, rel: str) -> int:
    """Drop an indexed file or every indexed file below a deleted directory.

    Filesystem backends may report a branch-switch directory removal as a
    single delete event for ``src/pkg`` instead of one event per child.  Matching
    both the exact path and the ``rel/`` prefix prevents stale indexed files
    from surviving that compact event.
    """
    from ken.retrieval.storage import delete_file_postings

    prefix = rel.rstrip("/") + "/"
    with conn:
        rows = conn.execute(
            "SELECT id FROM ci_files WHERE path = ? OR substr(path, 1, ?) = ?",
            (rel.rstrip("/"), len(prefix), prefix),
        ).fetchall()
        for row in rows:
            delete_file_postings(conn, int(row[0]))
        cur = conn.execute(
            "DELETE FROM ci_files WHERE path = ? OR substr(path, 1, ?) = ?",
            (rel.rstrip("/"), len(prefix), prefix),
        )
        return cur.rowcount


def _hash(data: bytes) -> bytes:
    return hashlib.blake2b(data, digest_size=32).digest()


def _is_unchanged(
    conn: sqlite3.Connection,
    rel: str,
    content_hash: bytes,
    *,
    need_embedding: bool,
    retrieval_policy: "PassagePolicy | None" = None,
) -> bool:
    """A row is unchanged iff hash + parser match.

    With ``need_embedding=True``, we additionally require the row's
    ``embedding`` column to be populated. This lets the daemon's warm
    pass (running with an embedder) re-process files that were
    structurally indexed by ``ken install`` (no embedder) without
    forcing the user to wait for fastembed during the install.
    """
    row = conn.execute(
        # A vector now counts whether it sits inline or in the mapped store.
        # Checking only the column would make every file look un-embedded on a
        # converted index, and the daemon's warm pass would re-encode the entire
        # repository on every startup, forever.
        "SELECT content_hash, parser_version, "
        "       (embedding IS NOT NULL OR vec_slot IS NOT NULL) AS has_emb "
        "FROM ci_files WHERE path = ?",
        (rel,),
    ).fetchone()
    if not row:
        return False
    if row["content_hash"] != content_hash or row["parser_version"] != PARSER_VERSION:
        return False
    if need_embedding and not row["has_emb"]:
        return False
    from ken.retrieval.passages import EXTRACTOR_VERSION, PassagePolicy
    policy = retrieval_policy or PassagePolicy()
    projection = conn.execute(
        "SELECT r.extractor_version,r.tokenizer_version,r.max_tokens "
        "FROM ci_retrieval_files r JOIN ci_files f ON f.id=r.file_id WHERE f.path=?", (rel,),
    ).fetchone()
    if projection is None or tuple(projection) != (
            EXTRACTOR_VERSION, policy.tokenizer_version, policy.max_tokens):
        return False
    return True


def _upsert_file_row(
    conn: sqlite3.Connection,
    rel: str,
    *,
    language: str | None,
    content_hash: bytes,
    mtime_ns: int,
    symbol_count: int,
    embedding: bytes | None = None,
) -> int:
    now_ms = int(time.time() * 1000)
    conn.execute(
        "INSERT INTO ci_files(path, language, content_hash, parser_version, symbol_count, mtime, indexed_at, embedding) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET "
        "  language = excluded.language, "
        "  content_hash = excluded.content_hash, "
        "  parser_version = excluded.parser_version, "
        "  symbol_count = excluded.symbol_count, "
        "  mtime = excluded.mtime, "
        "  indexed_at = excluded.indexed_at, "
        "  embedding = excluded.embedding",
        (rel, language, content_hash, PARSER_VERSION, symbol_count, mtime_ns, now_ms, embedding),
    )
    row = conn.execute("SELECT id FROM ci_files WHERE path = ?", (rel,)).fetchone()
    return int(row["id"])


def _insert_file_intent_source(
    conn: sqlite3.Connection,
    file_id: int,
    *,
    source_kind: str,
    text: str,
    embedding: bytes | None,
    weight: float = 1.0,
    vec_slot: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO ci_intent_sources(file_id, source_kind, text, embedding, vec_slot, weight, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (file_id, source_kind, text, embedding, vec_slot, weight, int(time.time() * 1000)),
    )


def _insert_symbol_intent_source(
    conn: sqlite3.Connection,
    file_id: int,
    symbol_id: int,
    *,
    source_kind: str,
    text: str,
    embedding: bytes | None,
    vec_slot: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO ci_intent_sources(file_id, symbol_id, source_kind, text, embedding, vec_slot, weight, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 1.0, ?)",
        (file_id, symbol_id, source_kind, text, embedding, vec_slot, int(time.time() * 1000)),
    )


# Extension precedence when a JS/TS relative import omits the suffix. TS first
# so `./foo` resolves to foo.ts over a co-located foo.js when both exist.
_JS_EXTS = (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs", ".cjs")


def _resolve_internal_imports(
    conn: sqlite3.Connection, project_root: Path | None = None
) -> None:
    """Resolve import module strings to indexed files.

    Resolution is dispatched by the *importing* file's language because every
    ecosystem locates modules differently: JS/TS use relative paths plus
    ``tsconfig``/``package.json`` aliases (read from the nearest config), Java
    maps a dotted package to a directory path, Python uses dotted modules. A
    generic path-based pass covers the rest.
    """
    imports = conn.execute(
        "SELECT i.id, i.to_module, f.path AS src, f.language AS lang "
        "FROM ci_imports i JOIN ci_files f ON f.id = i.from_file_id "
        "WHERE i.to_file_id IS NULL"
    ).fetchall()
    if not imports:
        return
    file_rows = conn.execute("SELECT id, path FROM ci_files").fetchall()
    files = [r["path"] for r in file_rows]
    files_set = set(files)
    by_path = {r["path"]: int(r["id"]) for r in file_rows}

    # Language-specific config-aware resolvers, built once.
    alias_resolver = None
    if project_root is not None:
        from ken.jsresolve import build_alias_resolver

        alias_resolver = build_alias_resolver(project_root, files, files_set)
    java_files = [p for p in files if p.endswith(".java")]
    cargo_dirs = sorted(
        (p.rsplit("/", 1)[0] if "/" in p else "" for p in files if p.endswith("Cargo.toml")),
        key=len, reverse=True,
    )
    go_mods = _go_modules(project_root, files) if project_root is not None else []
    go_by_dir = _files_by_dir(p for p in files if p.endswith(".go"))
    kotlin_files = [p for p in files if p.endswith((".kt", ".kts"))]
    php_psr4 = _php_psr4_maps(project_root, files)
    py_suffixes = _python_suffix_index(files)

    updates: list[tuple[int, int]] = []
    resolutions: list[tuple[str, int]] = []
    for row in imports:
        module = str(row["to_module"])
        src = row["src"]
        lang = row["lang"]
        import_id = int(row["id"])
        # 1. structural pass (relative JS/TS, dotted Python, generic path match)
        target = _resolve_import_target(
            module, files, files_set=files_set, source_path=src, py_suffixes=py_suffixes
        )
        # 2. config-aware JS/TS aliases + workspace packages
        if target is None and lang in ("typescript", "javascript") and alias_resolver is not None:
            target = alias_resolver.resolve(module, src, _match_js_module)
        # 3. Java dotted package -> directory path
        if target is None and lang == "java":
            target = _resolve_java_import(module, java_files)
        # 4. Rust crate/super/self module tree (Cargo crate root + mod.rs rules)
        if target is None and lang == "rust":
            target = _resolve_rust_import(module, src, files_set, cargo_dirs)
        # 5. Go module path (go.mod) -> package directory -> representative file
        if target is None and lang == "go":
            target = _resolve_go_import(module, src, go_mods, go_by_dir)
        # 6. Ruby require_relative -> sibling .rb file
        if target is None and lang == "ruby":
            target = _resolve_ruby_import(module, src, files_set)
        # 7. C/C++ quoted #include -> header (relative or unique path suffix)
        if target is None and lang == "cpp":
            target = _resolve_cpp_import(module, src, files_set)
        # 8. Kotlin dotted import -> file declaring that package directory
        if target is None and lang == "kotlin":
            target = _resolve_kotlin_import(module, kotlin_files)
        # 9. PHP `use` namespace -> PSR-4 (composer.json) or unique tail class
        if target is None and lang == "php":
            target = _resolve_php_import(module, php_psr4, files_set)

        if target is not None and target in by_path:
            updates.append((by_path[target], import_id))
            resolutions.append(("internal", import_id))
        else:
            resolutions.append((
                _classify_unresolved(module, lang, src, alias_resolver, go_mods, files_set),
                import_id,
            ))
    if updates:
        conn.executemany("UPDATE ci_imports SET to_file_id = ? WHERE id = ?", updates)
    if resolutions:
        conn.executemany("UPDATE ci_imports SET resolution = ? WHERE id = ?", resolutions)
    # Backfill rows resolved on earlier runs (before this column existed).
    conn.execute(
        "UPDATE ci_imports SET resolution = 'internal' "
        "WHERE to_file_id IS NOT NULL AND resolution IS NULL"
    )


def _classify_unresolved(module, lang, src, alias_resolver, go_mods, files_set) -> str:
    """Label an unresolved import 'external' (a real third-party/stdlib dep) or
    'unresolved' (looks internal but ken could not map it — a resolution gap).

    Shape-based: every ecosystem gives internal imports a recognisable form
    (relative, ``crate::``/``self::``/``super::``, a tsconfig alias, a workspace
    name, the project's own go module prefix, a dotted path that exists in the
    tree). Anything else is an external package.
    """
    m = module.strip().strip('"').strip("'").rstrip(";").strip()
    if lang in ("typescript", "javascript"):
        if m.startswith("./") or m.startswith("../"):
            return "unresolved"
        if alias_resolver is not None and alias_resolver.is_internal_shape(m, src):
            return "unresolved"
        return "external"
    if lang == "rust":
        head = m.split("::", 1)[0].split("{", 1)[0].strip()
        return "unresolved" if head in ("crate", "super", "self") else "external"
    if lang == "go":
        for _mdir, mpath in go_mods:
            if m == mpath or m.startswith(mpath + "/"):
                return "unresolved"
        return "external"
    if lang == "python":
        if m.startswith("."):
            return "unresolved"
        slash = m.replace(".", "/")
        if any(p == f"{slash}.py" or p.endswith(f"/{slash}.py")
               or p.endswith(f"/{slash}/__init__.py") for p in files_set):
            return "unresolved"  # target exists but was ambiguous
        return "external"
    if lang == "java":
        if m.startswith(("java.", "javax.", "jakarta.")):
            return "external"
        suffix = m.replace(".", "/") + ".java"
        return "unresolved" if any(p.endswith("/" + suffix) for p in files_set) else "external"
    if lang == "kotlin":
        if m.startswith((
            "kotlin.", "kotlinx.", "java.", "javax.", "jakarta.",
            "android.", "androidx.",
        )):
            return "external"
        pkg = m.rstrip("*").rstrip(".").rsplit(".", 1)[0] if "." in m else m
        pkgpath = pkg.replace(".", "/")
        return (
            "unresolved"
            if any(
                p.endswith((".kt", ".kts"))
                and ((d := p.rsplit("/", 1)[0] if "/" in p else "") == pkgpath
                     or d.endswith("/" + pkgpath))
                for p in files_set
            )
            else "external"
        )
    if lang == "php":
        # `use` names carry backslashes; require/include literals are paths.
        if "\\" in module or (not m.startswith((".", "/")) and not m.endswith(".php")):
            tail = m.lstrip("\\").replace("\\", "/").rsplit("/", 1)[-1]
            return (
                "unresolved"
                if any(p.endswith(f"/{tail}.php") or p == f"{tail}.php" for p in files_set)
                else "external"
            )
        return "unresolved" if (m.startswith((".", "/")) or m.endswith(".php")) else "external"
    if lang == "cpp":
        if module.lstrip().startswith('"'):  # quoted include = project-intent
            base = m.rsplit("/", 1)[-1]
            return (
                "unresolved"
                if any(p == m or p.endswith("/" + m) or p.endswith("/" + base)
                       for p in files_set)
                else "external"
            )
        return "external"  # angle-bracket / system header
    # Other languages: a relative-looking include is internal, else external.
    return "unresolved" if (m.startswith(".") or m.startswith("/")) else "external"


def _resolve_java_import(module: str, java_files: list[str]) -> str | None:
    """Resolve `com.foo.Bar` (or a static `com.foo.Bar.member`) to a .java file.

    Java packages map directly to directories, so the dotted name becomes a
    path suffix. We require a unique match and skip wildcard imports.
    """
    mod = module.strip().strip(";").strip()
    if not mod or mod.endswith(".*") or mod.endswith("*"):
        return None
    for candidate in (mod, mod.rsplit(".", 1)[0]):  # type, then static-member parent
        suffix = candidate.replace(".", "/") + ".java"
        matches = [p for p in java_files if p == suffix or p.endswith("/" + suffix)]
        if len(matches) == 1:
            return matches[0]
    return None


def _nearest_dir(dirs: list[str], source_path: str) -> str | None:
    """Longest directory in *dirs* (sorted desc by length) that contains source."""
    src_dir = source_path.rsplit("/", 1)[0] if "/" in source_path else ""
    for d in dirs:
        if d == "" or src_dir == d or src_dir.startswith(d + "/"):
            return d
    return None


def _resolve_rust_import(
    module: str, source_path: str, files_set: set[str], cargo_dirs: list[str]
) -> str | None:
    """Resolve crate::/super::/self:: (and bare internal modules) to a .rs file.

    Cargo puts the crate root at ``<crate>/src``; a module ``a::b`` lives at
    ``a/b.rs`` or ``a/b/mod.rs``. The final path segment is often an item
    (type/fn) rather than a module, so we try progressively shorter module
    paths and require a unique on-disk match.
    """
    mod = module.split("{", 1)[0].strip().strip(":")
    if not mod:
        return None
    parts = [p for p in mod.split("::") if p]
    # Glob import `use super::*;` / `self::*;` — the `*` is not a path segment.
    # These overwhelmingly appear in inline `#[cfg(test)] mod tests`, where
    # `super`/`self` refers to the importing file's own module, so resolve to
    # that file rather than treating `*` as a child or climbing a real dir.
    if parts and parts[-1] == "*":
        parts = parts[:-1]
        if parts and all(p in ("super", "self") for p in parts):
            return source_path if source_path in files_set else None
    cargo = _nearest_dir(cargo_dirs, source_path)
    croot = (cargo + "/src").lstrip("/") if cargo is not None else None
    src_dir = source_path.rsplit("/", 1)[0] if "/" in source_path else ""

    head = parts[0] if parts else ""
    if head == "crate":
        bases, segs = ([croot] if croot else []), parts[1:]
    elif head == "self":
        bases, segs = [src_dir], parts[1:]
    elif head == "super":
        base = src_dir
        rest = parts
        while rest and rest[0] == "super":
            base = base.rsplit("/", 1)[0] if "/" in base else ""
            rest = rest[1:]
        bases, segs = [base], rest
    else:
        # Bare internal module path (declared in the crate root), e.g. `config::X`.
        bases, segs = ([croot] if croot else []), parts

    for base in bases:
        if base is None:
            continue
        for k in range(len(segs), 0, -1):
            stem = "/".join([base, *segs[:k]]).strip("/")
            for cand in (f"{stem}.rs", f"{stem}/mod.rs"):
                if cand in files_set:
                    return cand
    return None


def _go_modules(project_root: Path, files: list[str]) -> list[tuple[str, str]]:
    """Read every go.mod into (dir, module_path), longest dir first."""
    mods: list[tuple[str, str]] = []
    for rel in files:
        if not rel.endswith("go.mod"):
            continue
        d = rel.rsplit("/", 1)[0] if "/" in rel else ""
        try:
            text = (project_root.resolve() / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("module "):
                mods.append((d, line[len("module "):].strip()))
                break
    return sorted(mods, key=lambda m: len(m[0]), reverse=True)


def _files_by_dir(paths) -> dict[str, list[str]]:
    by_dir: dict[str, list[str]] = {}
    for p in paths:
        d = p.rsplit("/", 1)[0] if "/" in p else ""
        by_dir.setdefault(d, []).append(p)
    return by_dir


def _resolve_go_import(
    module: str, source_path: str, go_mods: list[tuple[str, str]],
    go_by_dir: dict[str, list[str]],
) -> str | None:
    """Map a Go import path to its package directory's representative file.

    Go imports name a package (directory), not a file. We strip the nearest
    ``go.mod`` module prefix to get the in-repo directory and return its
    lexically-first non-test ``.go`` file as the edge target.
    """
    mod = module.strip().strip('"')
    src_dir = source_path.rsplit("/", 1)[0] if "/" in source_path else ""
    for mdir, mpath in go_mods:
        if mdir and not (src_dir == mdir or src_dir.startswith(mdir + "/")):
            continue
        if mod == mpath or mod.startswith(mpath + "/"):
            rel = mod[len(mpath):].strip("/")
            pkg_dir = f"{mdir}/{rel}".strip("/") if rel else mdir
            candidates = sorted(
                f for f in go_by_dir.get(pkg_dir, []) if not f.endswith("_test.go")
            )
            if candidates:
                return candidates[0]
            return None
    return None


def _resolve_ruby_import(
    module: str, source_path: str, files_set: set[str]
) -> str | None:
    """Resolve a Ruby ``require_relative`` path to an indexed ``.rb`` file.

    ``require_relative 'bar/baz'`` is the only reliably-internal Ruby load form;
    the parser normalises it to a ``./``-prefixed path with the implicit ``.rb``
    extension dropped. We join against the requiring file's directory and try the
    bare path then the ``.rb`` suffix.
    """
    mod = module.strip().strip("'\"")
    if not (mod.startswith("./") or mod.startswith("../")):
        return None
    joined = _join_relative(source_path, mod)
    for cand in (joined, f"{joined}.rb"):
        if cand in files_set:
            return cand
    return None


def _resolve_cpp_import(
    module: str, source_path: str, files_set: set[str]
) -> str | None:
    """Resolve a quoted ``#include "path"`` to an indexed header.

    The parser keeps the quote style: ``"util/helper.hpp"`` (project-intent) vs a
    bare ``vector`` (angle-bracket system header). Only quoted includes resolve —
    relative against the including file's dir, else as a unique path suffix.
    """
    if not module.lstrip().startswith('"'):
        return None  # angle-bracket / system header — never in-tree
    inc = module.strip().strip('"')
    if not inc:
        return None
    if inc.startswith("./") or inc.startswith("../"):
        joined = _join_relative(source_path, inc)
        return joined if joined in files_set else None
    matches = [p for p in files_set if p == inc or p.endswith("/" + inc)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:  # prefer a header inside the importer's own subtree
        src_top = source_path.split("/", 1)[0]
        same = [p for p in matches if p.split("/", 1)[0] == src_top]
        if len(same) == 1:
            return same[0]
    return None


def _resolve_kotlin_import(module: str, kotlin_files: list[str]) -> str | None:
    """Resolve a dotted Kotlin import to the file declaring its package.

    Unlike Java a Kotlin file name need not match the imported class, so we map
    the import's *package* prefix (all but the final symbol segment) to the
    directory holding ``.kt`` files and require a unique containing file.
    """
    mod = module.strip().strip(";").strip()
    if not mod or mod.endswith("*"):
        return None
    pkg = mod.rsplit(".", 1)[0]  # drop the trailing class/fn symbol
    if not pkg:
        return None
    pkgpath = pkg.replace(".", "/")
    matches = [
        p for p in kotlin_files
        if (d := p.rsplit("/", 1)[0] if "/" in p else "") == pkgpath
        or d.endswith("/" + pkgpath)
    ]
    return matches[0] if len(matches) == 1 else None


def _php_psr4_maps(project_root: Path | None, files: list[str]) -> list[tuple[str, str]]:
    """Read every composer.json's PSR-4 map as (namespace_prefix, base_dir).

    ``autoload."psr-4"`` (and ``autoload-dev``) map a backslash namespace prefix
    (``App\\``) to a base dir (``src/``) relative to the composer.json's dir.
    Longest prefix first so the most specific map wins.
    """
    if project_root is None:
        return []
    maps: list[tuple[str, str]] = []
    for rel in files:
        if not rel.endswith("composer.json"):
            continue
        base = rel.rsplit("/", 1)[0] if "/" in rel else ""
        try:
            data = json.loads((project_root.resolve() / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for section in ("autoload", "autoload-dev"):
            psr4 = (data.get(section) or {}).get("psr-4") or {}
            for prefix, dirs in psr4.items():
                for d in dirs if isinstance(dirs, list) else [dirs]:
                    full = f"{base}/{d}".strip("/") if base else str(d).strip("/")
                    maps.append((prefix, full))
    return sorted(maps, key=lambda m: len(m[0]), reverse=True)


def _resolve_php_import(
    module: str, psr4_maps: list[tuple[str, str]], files_set: set[str]
) -> str | None:
    """Resolve a PHP ``use`` namespace via PSR-4, else by unique tail-class match."""
    name = module.strip().strip(";").lstrip("\\")
    if not name:
        return None
    for prefix, base in psr4_maps:
        pfx = prefix.lstrip("\\")
        if name.startswith(pfx):
            rest = name[len(pfx):].strip("\\").replace("\\", "/")
            cand = f"{base}/{rest}.php".strip("/")
            if cand in files_set:
                return cand
    tail = name.replace("\\", "/").rsplit("/", 1)[-1]
    matches = [p for p in files_set if p.endswith(f"/{tail}.php") or p == f"{tail}.php"]
    return matches[0] if len(matches) == 1 else None


def _python_suffix_index(files: Iterable[str]) -> dict[str, list[str]]:
    """``"/a/b.py" -> [paths ending in it]``, for the dotted-Python fallback.

    Without it, that fallback is a scan of every indexed file for every
    unresolved import — 751 files x 2 350 imports came to 1.18 million
    ``str.endswith`` calls on one real project, half a second of the install.
    Only ``.py`` paths are indexed because that is the only suffix the fallback
    ever asks about, and only at ``/`` boundaries, which is what ``endswith``
    was matching.
    """
    index: dict[str, list[str]] = {}
    for path in files:
        if not path.endswith(".py"):
            continue
        parts = path.split("/")
        for i in range(1, len(parts)):
            index.setdefault("/" + "/".join(parts[i:]), []).append(path)
    return index


def _resolve_import_target(
    module: str,
    files: list[str],
    *,
    files_set: set[str] | None = None,
    source_path: str | None = None,
    py_suffixes: dict[str, list[str]] | None = None,
) -> str | None:
    mod = module.strip().strip("'\"")
    if not mod:
        return None
    if files_set is None:
        files_set = set(files)

    # JS/TS relative import: resolve against the importing file's directory,
    # with extension and index-file fallbacks. This is the bulk of real
    # internal edges in TS/JS projects and cannot be resolved globally.
    if source_path is not None and (mod.startswith("./") or mod.startswith("../")):
        return _match_js_module(_join_relative(source_path, mod), files_set)

    if mod.startswith("."):
        mod = mod.lstrip(".")
    slash = mod.replace(".", "/")
    candidates = {
        f"{slash}.py",
        f"{slash}/__init__.py",
        f"{slash}.ts",
        f"{slash}.tsx",
        f"{slash}.js",
        f"{slash}.jsx",
        f"{slash}.go",
        f"{slash}.java",
        f"{slash}.rs",
        f"{slash}.dart",
    }
    if "/" in mod:
        candidates.update({mod, f"{mod}.py", f"{mod}.ts", f"{mod}.js"})
    if py_suffixes is None:
        py_suffixes = _python_suffix_index(files)
    matches = set(candidates) & files_set
    matches.update(py_suffixes.get(f"/{slash}.py", ()))
    unique = sorted(matches)
    return unique[0] if len(unique) == 1 else None


def _join_relative(source_path: str, mod: str) -> str:
    """Resolve a `./` or `../` module against the importer's directory (posix)."""
    parts = source_path.split("/")[:-1]  # directory of the importing file
    for seg in mod.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if parts:
                parts.pop()
        else:
            parts.append(seg)
    return "/".join(parts)


def _match_js_module(joined: str, files_set: set[str]) -> str | None:
    """Map a resolved relative base path to an indexed file (ext / index fallback).

    Handles the TS ESM convention where source ``foo.ts`` is imported as
    ``foo.js``: we strip a trailing code extension before trying the real ones,
    so ``./foo.js`` resolves to ``foo.ts`` when that is what is on disk.
    """
    if not joined:
        return None
    if joined in files_set:  # exact path (incl. non-code assets like .json)
        return joined
    stem = joined
    for ext in (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"):
        if joined.endswith(ext):
            stem = joined[: -len(ext)]
            break
    for ext in _JS_EXTS:
        if stem + ext in files_set:
            return stem + ext
    for ext in _JS_EXTS:
        candidate = f"{stem}/index{ext}"
        if candidate in files_set:
            return candidate
    return None


_PLAIN_TEXT_EXTS = {
    ".md",
    ".rst",
    ".txt",
    ".sh",
    ".toml",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
}
_PLAIN_TEXT_MAX_CHARS = 4000
_PLAIN_TEXT_CHUNK_CHARS = 1200


def _plain_text_intents(rel_posix: str, data: bytes) -> list[str]:
    """Extract compact purpose strings from unparsed project text files."""
    path = Path(rel_posix)
    if path.suffix.lower() not in _PLAIN_TEXT_EXTS:
        return []
    if len(path.parts) > 2:
        return []

    raw = data.decode("utf-8", errors="ignore")
    if path.suffix.lower() in {".md", ".rst"}:
        return _section_intents(raw)
    intent = _clean_plain_text(raw, path)
    return [intent] if intent else []


def _section_intents(raw: str) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    for line in raw.splitlines():
        text = line.strip()
        if text.startswith("#") and current:
            _append_intent_chunk(chunks, current)
            current = []
        if text:
            current.append(text.lstrip("#").strip())
    _append_intent_chunk(chunks, current)
    return chunks[:8]


def _append_intent_chunk(chunks: list[str], lines: list[str]) -> None:
    text = " ".join(" ".join(lines).split())
    if text:
        chunks.append(text[:_PLAIN_TEXT_CHUNK_CHARS])


def _clean_plain_text(raw: str, path: Path) -> str | None:
    lines: list[str] = []
    for line in raw.splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith("<!--") or text.startswith("//"):
            continue
        if path.suffix.lower() == ".sh" and text.startswith("#") and not text.startswith("#!"):
            continue
        if path.suffix.lower() in {".json", ".jsonl"} and text in {"{", "}", "[", "]"}:
            continue
        lines.append(text.lstrip("#").strip())
        if sum(len(item) for item in lines) >= _PLAIN_TEXT_MAX_CHARS:
            break
    if not lines:
        return None
    text = " ".join(lines)
    return " ".join(text.split())[:_PLAIN_TEXT_MAX_CHARS]
