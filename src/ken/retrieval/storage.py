"""File-transactional projections of canonical code identities and source passages."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Sequence

from ken.retrieval.model import EntityKey, Passage, Span
from ken.retrieval.passages import EXTRACTOR_VERSION, PassagePolicy
from ken.retrieval.tokenization import code_tokens


def generation(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key='retrieval_generation'").fetchone()
    return int(row[0]) if row else 0


def replace_file_passages(conn: sqlite3.Connection, file_id: int,
                          passages: list[Passage], generation_id: int | None = None, *,
                          source_hash: str | None = None,
                          policy: PassagePolicy | None = None) -> list[int]:
    """Publish inside the caller's transaction; never commit a partial file."""
    if not conn.in_transaction:
        raise ValueError("passage replacement requires the file transaction")
    policy = policy or PassagePolicy()
    symbols = {(r["kind"], r["qualname"], r["line_start"], r["line_end"]): r["id"]
               for r in conn.execute("SELECT * FROM ci_symbols WHERE file_id=?", (file_id,))}
    conn.execute("DELETE FROM ci_passages WHERE file_id=?", (file_id,))
    ids = []
    length_rows: list[tuple[int, str, int]] = []
    term_rows: list[tuple[int, str, str, int]] = []
    for p in passages:
        symbol_id = None
        if p.entity.qualname is not None:
            key = (p.entity.kind, p.entity.qualname, p.entity_span.start_line, p.entity_span.end_line)
            if key not in symbols:
                raise ValueError(f"passage has no canonical symbol: {p.entity.qualname}")
            symbol_id = symbols[key]
        cur = conn.execute(
            "INSERT INTO ci_passages(file_id,symbol_id,line_start,line_end,fields_json,role,split_reason,implementation_start_line) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (file_id, symbol_id, p.span.start_line, p.span.end_line,
             json.dumps(p.fields, ensure_ascii=False, separators=(",", ":")), p.role, p.split_reason,
             p.implementation_start_line),
        )
        if cur.lastrowid is None:
            raise RuntimeError("source passage insert did not return its identity")
        passage_id = cur.lastrowid
        ids.append(passage_id)
        for name, text in p.fields.items():
            counts = Counter(code_tokens(text))
            length_rows.append((passage_id, name, sum(counts.values())))
            for term, count in counts.items():
                term_rows.append((passage_id, name, term, count))
    if length_rows:
        conn.executemany(
            "INSERT INTO ci_passage_lengths(passage_id,field,length) VALUES (?,?,?)",
            length_rows,
        )
    if term_rows:
        conn.executemany(
            "INSERT INTO ci_passage_terms(passage_id,field,term,tf) VALUES (?,?,?,?)",
            term_rows,
        )
    digest = source_hash or (passages[0].source_hash if passages else hashlib.sha256(b"").hexdigest())
    if any(p.source_hash != digest for p in passages):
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
