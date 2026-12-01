"""File-transactional projections of canonical code identities and source passages."""
from __future__ import annotations

import array
import hashlib
import itertools
import json
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ken.retrieval.model import EntityKey, Passage, Span
from ken.retrieval.passages import EXTRACTOR_VERSION, PassagePolicy
from ken.retrieval.tokenization import code_token_counts


_SQLITE_MULTIROW_BATCH = 500
_POSTINGS_MULTIROW_BATCH = 500
POSTING_FIELDS: tuple[str, ...] = ("body", "documentation", "identity", "path", "signature")
FIELD_TO_ID: dict[str, int] = {name: idx for idx, name in enumerate(POSTING_FIELDS)}
_IS_LITTLE_ENDIAN = sys.byteorder == "little"


def _array_to_le_bytes(arr: array.array) -> bytes | memoryview:
    if _IS_LITTLE_ENDIAN:
        return memoryview(arr)
    copy = array.array("I", arr)
    copy.byteswap()
    return copy.tobytes()


@dataclass(frozen=True)
class PreparedPassageRecord:
    """Pre-tokenized, serialized passage payload ready for bulk SQLite insertion."""

    symbol_key: tuple[str, str, int, int] | None
    line_start: int
    line_end: int
    fields_json: str
    role: str
    split_reason: str | None
    implementation_start_line: int | None
    source_hash: str
    lengths: tuple[tuple[str, int], ...]
    # Pre-packed (term, (tf << 3) | field_id) pairs computed inside worker processes.
    packed_terms: tuple[tuple[str, int], ...]


def prepare_passage_records(passages: Sequence[Passage]) -> list[PreparedPassageRecord]:
    """Serialize fields and compute packed lexical term counts outside SQLite writes.

    Field strings other than ``body`` (``path``, ``identity``, ``signature``,
    ``documentation``) repeat verbatim across passages of the same symbol/file,
    so a per-call cache avoids redundant tokenization.
    """
    field_cache: dict[str, tuple[int, list[tuple[str, int]]]] = {}
    records: list[PreparedPassageRecord] = []
    dumps = json.dumps
    field_to_id = FIELD_TO_ID
    for p in passages:
        symbol_key = (
            (p.entity.kind, p.entity.qualname, p.entity_span.start_line, p.entity_span.end_line)
            if p.entity.qualname is not None
            else None
        )
        lengths: list[tuple[str, int]] = []
        packed_terms: list[tuple[str, int]] = []
        for name in sorted(p.fields):
            text = p.fields[name]
            if name != "body":
                cached = field_cache.get(text)
                if cached is None:
                    cached = code_token_counts(text)
                    field_cache[text] = cached
                total, pairs = cached
            else:
                total, pairs = code_token_counts(text)
            lengths.append((name, total))
            fid = field_to_id[name]
            for term, tf in pairs:
                packed_terms.append((term, (tf << 3) | fid))
        records.append(
            PreparedPassageRecord(
                symbol_key=symbol_key,
                line_start=p.span.start_line,
                line_end=p.span.end_line,
                fields_json=dumps(p.fields, ensure_ascii=False, separators=(",", ":")),
                role=p.role,
                split_reason=p.split_reason,
                implementation_start_line=p.implementation_start_line,
                source_hash=p.source_hash,
                lengths=tuple(lengths),
                packed_terms=tuple(packed_terms),
            )
        )
    return records


def flush_bulk_term_postings(
    conn: sqlite3.Connection,
    postings_acc: Mapping[str, array.array],
    *,
    segment_id: int = 0,
) -> None:
    """Write accumulated term postings in sorted PK order as compact binary blobs."""
    if not postings_acc:
        return
    rows = [
        (term, segment_id, _array_to_le_bytes(arr))
        for term, arr in sorted(postings_acc.items())
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO ci_term_postings(term,segment_id,postings) VALUES (?,?,?)",
        rows,
    )


def delete_file_postings(conn: sqlite3.Connection, file_id: int) -> None:
    """Remove per-file incremental postings for *file_id*, if any were recorded."""
    row = conn.execute(
        "SELECT terms_blob FROM ci_file_posting_terms WHERE file_id=?",
        (file_id,),
    ).fetchone()
    if row is None:
        return
    raw = bytes(row[0])
    if raw:
        terms = raw.decode("utf-8").split("\x00")
        for start in range(0, len(terms), 900):
            batch = terms[start : start + 900]
            placeholders = ",".join("?" for _ in batch)
            conn.execute(
                f"DELETE FROM ci_term_postings WHERE segment_id=? AND term IN ({placeholders})",
                (file_id, *batch),
            )
    conn.execute("DELETE FROM ci_file_posting_terms WHERE file_id=?", (file_id,))


def _insert_many_rows(
    conn: sqlite3.Connection,
    sql_prefix: str,
    placeholder: str,
    rows: Sequence[tuple],
    batch_size: int = _SQLITE_MULTIROW_BATCH,
) -> None:
    """Insert *rows* via multi-row ``VALUES`` statements to amortize SQLite VM overhead."""
    n = len(rows)
    if not n:
        return
    chain = itertools.chain.from_iterable
    full_end = (n // batch_size) * batch_size
    if full_end:
        sql_full = sql_prefix + ",".join(placeholder for _ in range(batch_size))
        for start in range(0, full_end, batch_size):
            conn.execute(sql_full, tuple(chain(rows[start : start + batch_size])))
    if full_end < n:
        rem = rows[full_end:]
        sql_rem = sql_prefix + ",".join(placeholder for _ in range(len(rem)))
        conn.execute(sql_rem, tuple(chain(rem)))


def generation(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='retrieval_generation'").fetchone()
    return int(row[0]) if row else 0


def replace_file_passages(conn: sqlite3.Connection, file_id: int,
                          passages: list[Passage], generation_id: int | None = None, *,
                          source_hash: str | None = None,
                          policy: PassagePolicy | None = None,
                          prepared: Sequence[PreparedPassageRecord] | None = None,
                          known_new: bool = False,
                          symbols_by_key: Mapping[tuple[str, str, int, int], int] | None = None,
                          postings_acc: dict[str, array.array] | None = None) -> list[int]:
    """Publish inside the caller's transaction; never commit a partial file."""
    if not conn.in_transaction:
        raise ValueError("passage replacement requires the file transaction")
    policy = policy or PassagePolicy()
    records = list(prepared) if prepared is not None else prepare_passage_records(passages)
    if symbols_by_key is not None:
        symbols: Mapping[tuple[str, str, int, int], int] = symbols_by_key
    elif any(rec.symbol_key is not None for rec in records):
        cur = conn.cursor()
        cur.row_factory = None
        symbols = {
            (r[1], r[2], r[3], r[4]): r[0]
            for r in cur.execute(
                "SELECT id, kind, qualname, line_start, line_end FROM ci_symbols WHERE file_id=?",
                (file_id,),
            )
        }
    else:
        symbols = {}
    if not known_new:
        conn.execute("DELETE FROM ci_passages WHERE file_id=?", (file_id,))
        delete_file_postings(conn, file_id)
    ids: list[int] = []
    passage_rows: list[tuple] = []
    for rec in records:
        symbol_id = None
        if rec.symbol_key is not None:
            if rec.symbol_key not in symbols:
                raise ValueError(f"passage has no canonical symbol: {rec.symbol_key[1]}")
            symbol_id = symbols[rec.symbol_key]
        passage_rows.append((
            file_id, symbol_id, rec.line_start, rec.line_end,
            rec.fields_json, rec.role, rec.split_reason, rec.implementation_start_line,
        ))
    if passage_rows:
        chain = itertools.chain.from_iterable
        cur = conn.cursor()
        cur.row_factory = None
        # 8 params/row -> 500 rows = 4,000 params (well under SQLite's 32,766 limit).
        for start in range(0, len(passage_rows), _SQLITE_MULTIROW_BATCH):
            batch = passage_rows[start : start + _SQLITE_MULTIROW_BATCH]
            sql = (
                "INSERT INTO ci_passages(file_id,symbol_id,line_start,line_end,fields_json,"
                "role,split_reason,implementation_start_line) VALUES "
                + ",".join("(?,?,?,?,?,?,?,?)" for _ in range(len(batch)))
                + " RETURNING id"
            )
            returned = [int(r[0]) for r in cur.execute(sql, tuple(chain(batch))).fetchall()]
            if len(returned) != len(batch):
                raise RuntimeError("source passage insert did not return its identity")
            ids.extend(returned)
    length_rows: list[tuple[int, str, int]] = []
    target_acc = postings_acc if postings_acc is not None else {}
    acc_get = target_acc.get
    array_cls = array.array
    for passage_id, rec in zip(ids, records, strict=True):
        for field_name, length in rec.lengths:
            length_rows.append((passage_id, field_name, length))
        for term, packed in rec.packed_terms:
            buf = acc_get(term)
            if buf is None:
                buf = array_cls("I", (passage_id, packed))
                target_acc[term] = buf
            else:
                buf.append(passage_id)
                buf.append(packed)
    if length_rows:
        _insert_many_rows(
            conn,
            "INSERT INTO ci_passage_lengths(passage_id,field,length) VALUES ",
            "(?,?,?)",
            length_rows,
            batch_size=_SQLITE_MULTIROW_BATCH,
        )
    if postings_acc is None and target_acc:
        # Incremental per-file segment: segment_id = file_id (> 0).
        flush_bulk_term_postings(conn, target_acc, segment_id=file_id)
        terms_blob = "\x00".join(target_acc).encode("utf-8")
        conn.execute(
            "INSERT OR REPLACE INTO ci_file_posting_terms(file_id,terms_blob) VALUES (?,?)",
            (file_id, terms_blob),
        )
    digest = source_hash or (records[0].source_hash if records else hashlib.sha256(b"").hexdigest())
    if any(rec.source_hash != digest for rec in records):
        raise ValueError("mixed source generations in passage replacement")
    conn.execute(
        "INSERT INTO ci_retrieval_files(file_id,source_hash,extractor_version,tokenizer_version,max_tokens) "
        "VALUES (?,?,?,?,?) ON CONFLICT(file_id) DO UPDATE SET "
        "source_hash=excluded.source_hash,extractor_version=excluded.extractor_version,"
        "tokenizer_version=excluded.tokenizer_version,max_tokens=excluded.max_tokens",
        (file_id, digest, EXTRACTOR_VERSION, policy.tokenizer_version, policy.max_tokens),
    )
    return ids


def source_extractor_current(conn: sqlite3.Connection) -> bool:
    """Whether all admitted source follows the current extraction contract."""
    return conn.execute(
        "SELECT 1 FROM ci_retrieval_files WHERE extractor_version != ? LIMIT 1",
        (EXTRACTOR_VERSION,),
    ).fetchone() is None


def load_passage_map(conn: sqlite3.Connection, ids: Sequence[int] | None = None) -> dict[int, Passage]:
    if ids is not None and not ids:
        return {}
    if not source_extractor_current(conn):
        from ken.retrieval.embedding_store import IndexVersionError
        raise IndexVersionError("source extraction policy changed; prepare the search index again")
    cur = conn.cursor()
    cur.row_factory = None
    select_passages = (
        "SELECT p.id, p.file_id, p.symbol_id, p.line_start, p.line_end, "
        "       p.fields_json, p.role, p.split_reason, p.implementation_start_line, "
        "       f.path, f.language, r.source_hash "
        "FROM ci_passages p "
        "JOIN ci_files f ON f.id=p.file_id "
        "JOIN ci_retrieval_files r ON r.file_id=p.file_id "
    )
    if ids is None:
        rows = cur.execute(select_passages + "ORDER BY p.file_id, p.line_start, p.id").fetchall()
    else:
        rows = []
        id_list = list(ids)
        for start in range(0, len(id_list), 500):
            batch = id_list[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            rows.extend(
                cur.execute(
                    select_passages + f"WHERE p.id IN ({placeholders})",
                    batch,
                ).fetchall()
            )
        rows.sort(key=lambda r: (r[1], r[3], r[0]))
    if not rows:
        return {}

    symbols: dict[int, tuple[EntityKey, Span]] = {}
    ordinals: dict[tuple[str, str, str], int] = {}
    select_symbols = (
        "SELECT s.id, s.kind, s.name, s.qualname, s.line_start, s.line_end, f.path "
        "FROM ci_symbols s JOIN ci_files f ON f.id=s.file_id "
    )
    if ids is None:
        sym_rows = cur.execute(select_symbols + "ORDER BY s.file_id, s.line_start, s.id")
        for sid, kind, raw_name, qualname, line_start, line_end, path in sym_rows:
            key = (path, kind, qualname)
            ordinal = ordinals.get(key, 0)
            ordinals[key] = ordinal + 1
            name = qualname or raw_name
            owner = name.rsplit(".", 1)[0] if "." in name else None
            symbols[sid] = (EntityKey(path, kind, name, owner, ordinal), Span(line_start, line_end))
    else:
        file_ids = sorted({r[1] for r in rows})
        for start in range(0, len(file_ids), 500):
            batch = file_ids[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            sym_rows = cur.execute(
                select_symbols + f"WHERE s.file_id IN ({placeholders}) "
                "ORDER BY s.file_id, s.line_start, s.id",
                batch,
            )
            for sid, kind, raw_name, qualname, line_start, line_end, path in sym_rows:
                key = (path, kind, qualname)
                ordinal = ordinals.get(key, 0)
                ordinals[key] = ordinal + 1
                name = qualname or raw_name
                owner = name.rsplit(".", 1)[0] if "." in name else None
                symbols[sid] = (EntityKey(path, kind, name, owner, ordinal), Span(line_start, line_end))

    loads = json.loads
    out: dict[int, Passage] = {}
    for (
        pid, _file_id, symbol_id, line_start, line_end,
        fields_json, role, split_reason, impl_start,
        path, language, source_hash,
    ) in rows:
        span = Span(line_start, line_end)
        sym = symbols.get(symbol_id) if symbol_id is not None else None
        if sym is not None:
            identity, extent = sym
        else:
            identity, extent = EntityKey(path, "module", None), span
        out[pid] = Passage(
            identity,
            span,
            loads(fields_json),
            source_hash,
            extent,
            language or "text",
            role,
            split_reason,
            implementation_start_line=impl_start,
        )
    return out


def load_passages(conn: sqlite3.Connection, entity: EntityKey | None = None) -> list[Passage]:
    return [p for p in load_passage_map(conn).values() if entity is None or p.entity == entity]
