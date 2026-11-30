"""Persistent findings for future coding sessions."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ken.embedder import configure_for_project, cosine_against, get_embedder, stack_embeddings, vec_to_blob

DEFAULT_RECALL_MIN_SCORE = 0.25
FINDING_KINDS = {"finding", "persistent_rule", "experimental_finding", "hypothesis"}


def normalize_workspace(path: Path | str | None) -> str | None:
    """Canonical POSIX path string for a workspace root, or None if unset."""
    if path is None:
        return None
    raw = str(path).strip()
    if not raw:
        return None
    return Path(raw).expanduser().resolve().as_posix()


def _infer_root_from_path(path: Path) -> Path:
    """Walk up from *path* for a project marker (.ken/meta.json or .git)."""
    start = path if path.is_dir() else path.parent
    for parent in (start, *start.parents):
        if (parent / ".ken" / "meta.json").is_file() or (parent / ".git").exists():
            return parent
    return start


def infer_workspace(
    conn: sqlite3.Connection,
    *,
    project_root: Path | None = None,
    anchor_file: str | None = None,
    workspace: Path | str | None = None,
) -> str | None:
    """Determine which workspace a finding belongs to.

    Precedence:
      1. Explicit *workspace* argument
      2. Absolute *anchor_file* outside *project_root* (walked up to its repo root)
      3. *project_root* (or the DB's owning project root)
      4. Absolute *anchor_file* when no project root is known
    """
    explicit = normalize_workspace(workspace)
    if explicit is not None:
        return explicit

    from ken.knowledge import records

    base_root = project_root or records.project_root(conn)
    base_resolved = base_root.expanduser().resolve() if base_root is not None else None

    if isinstance(anchor_file, str) and anchor_file.strip():
        anchor_path = Path(anchor_file.strip()).expanduser()
        if anchor_path.is_absolute():
            anchor_resolved = anchor_path.resolve()
            if base_resolved is not None:
                try:
                    anchor_resolved.relative_to(base_resolved)
                    return base_resolved.as_posix()
                except ValueError:
                    return _infer_root_from_path(anchor_resolved).as_posix()
            return _infer_root_from_path(anchor_resolved).as_posix()

    if base_resolved is not None:
        return base_resolved.as_posix()
    return None


def _has_workspace_column(conn: sqlite3.Connection) -> bool:
    cols = {
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(cr_findings)").fetchall()
    }
    return "workspace" in cols


def _ensure_workspace_column(conn: sqlite3.Connection) -> bool:
    if _has_workspace_column(conn):
        return True
    try:
        conn.execute("ALTER TABLE cr_findings ADD COLUMN workspace TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cr_findings_workspace ON cr_findings(workspace)"
        )
        return True
    except sqlite3.OperationalError:
        return _has_workspace_column(conn)


def _legacy_anchor_outside_workspace(
    conn: sqlite3.Connection, finding_id: int, active_workspace: str
) -> bool:
    """Return True if a legacy (workspace=NULL) finding is anchored to a file in another project."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cr_finding_refs'"
    ).fetchone()
    if not exists:
        return False
    rows = conn.execute(
        "SELECT ref_key FROM cr_finding_refs WHERE finding_id = ? AND ref_kind = 'file' AND method = 'anchor'",
        (finding_id,),
    ).fetchall()
    active_root = Path(active_workspace)
    for r in rows:
        raw = str(r["ref_key"] or "").strip()
        if not raw:
            continue
        p = Path(raw).expanduser()
        if not p.is_absolute():
            continue
        try:
            p.resolve().relative_to(active_root)
        except ValueError:
            return True
    return False


def _row_matches_workspace(
    conn: sqlite3.Connection,
    finding_id: int | None,
    row_workspace: str | None,
    active_workspace: str | None,
) -> bool:
    if active_workspace is None:
        return True
    ws = normalize_workspace(row_workspace)
    if ws is not None:
        return ws == active_workspace
    if finding_id is not None and _legacy_anchor_outside_workspace(
        conn, finding_id, active_workspace
    ):
        return False
    return True


def remember(
    conn: sqlite3.Connection,
    topic: str,
    content: str,
    tags: list[str] | None = None,
    kind: str | None = None,
    anchors: dict[str, str] | None = None,
    justification: dict[str, Any] | None = None,
    project_root: Path | None = None,
    workspace: Path | str | None = None,
) -> dict:
    """Store or update a reusable finding.

    *anchors* declares what the memory is about — ``{"file": "src/a.py"}``,
    ``{"tool": "pytest"}``, and so on (see ``findings_graph.ANCHOR_KINDS``).
    An anchored finding can be looked up by the thing that provoked it
    instead of by a query, which is what lets a caller surface it at the
    moment it becomes relevant rather than hoping someone searches for it.
    """
    topic = topic.strip()
    content = content.strip()
    if not topic or not content:
        return {"ok": False, "error": "topic and content must be non-empty"}
    from ken.knowledge import records

    resolved_workspace = infer_workspace(
        conn,
        project_root=project_root,
        anchor_file=(anchors or {}).get("file"),
        workspace=workspace,
    )
    effective_root = (
        Path(resolved_workspace)
        if workspace is not None and resolved_workspace is not None
        else (project_root or records.project_root(conn))
    )
    try:
        prepared = (
            records.prepare(justification, effective_root)
            if justification is not None
            else None
        )
    except (ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}
    clean_tags = [t for t in (tags or []) if isinstance(t, str)]
    if kind is not None:
        kind = kind.strip()
        if kind not in FINDING_KINDS:
            return {
                "ok": False,
                "error": f"kind must be one of: {', '.join(sorted(FINDING_KINDS))}",
            }
        clean_tags = [t for t in clean_tags if not t.startswith(("kind:", "type:"))]
        clean_tags.append(f"kind:{kind}")
    tags_json = json.dumps(clean_tags)
    embed_text = f"{topic}\n\n{content[:1024]}"
    try:
        configure_for_project(conn)
        # A stored finding is a *document*; ``recall`` supplies the query side.
        # Asymmetric models (e5, Qwen3) encode the two differently, so using
        # embed_query here would file every finding in the query space and
        # then search it with another query vector.
        emb = vec_to_blob(get_embedder().embed_passages([embed_text])[0])
    except Exception:  # pragma: no cover
        emb = None
    now_ms = int(time.time() * 1000)

    from ken.findings_graph import apply_remember, ensure_finding_graph, graph_enabled

    # Ensure tables + any pending backfill BEFORE opening the write txn, so
    # ensure's own BEGIN can't nest inside ours. Best-effort: a graph failure
    # here must never cost the user their finding.
    enabled = False
    try:
        ensure_finding_graph(conn)
        enabled = graph_enabled(conn)
    except Exception:  # pragma: no cover - defensive
        enabled = False
    try:
        records.ensure_schema(conn)
        has_ws = _ensure_workspace_column(conn)
        conn.execute("BEGIN IMMEDIATE")
        if has_ws:
            conn.execute(
                """
                INSERT INTO cr_findings(topic, content, tags, embedding, created_at, updated_at, workspace)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(topic) DO UPDATE SET
                    content = excluded.content,
                    tags = excluded.tags,
                    embedding = excluded.embedding,
                    updated_at = excluded.updated_at,
                    workspace = COALESCE(excluded.workspace, cr_findings.workspace)
                """,
                (topic, content, tags_json, emb, now_ms, now_ms, resolved_workspace),
            )
        else:
            conn.execute(
                """
                INSERT INTO cr_findings(topic, content, tags, embedding, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(topic) DO UPDATE SET
                    content = excluded.content,
                    tags = excluded.tags,
                    embedding = excluded.embedding,
                    updated_at = excluded.updated_at
                """,
                (topic, content, tags_json, emb, now_ms, now_ms),
            )
        # last_insert_rowid() is wrong on the DO UPDATE path — look the id up.
        row = conn.execute("SELECT id FROM cr_findings WHERE topic = ?", (topic,)).fetchone()
        records.save(conn, int(row["id"]), prepared)
        if enabled:
            apply_remember(conn, int(row["id"]), f"{topic}\n{content}")
        if anchors:
            # After apply_remember: recompute_finding_refs spares anchors, but
            # writing them second keeps the order independent of that promise.
            # Isolated because the refs table belongs to the graph subsystem,
            # and the rule there is that a graph failure never costs the user
            # their finding — losing an anchor is recoverable, losing the
            # content is not.
            try:
                from ken.findings_graph import set_finding_anchors

                stored_anchors = set_finding_anchors(
                    conn, int(row["id"]), anchors, now_ms,
                )
            except Exception:  # pragma: no cover - defensive
                stored_anchors = 0
        conn.execute("COMMIT")
    except Exception as exc:  # pragma: no cover - defensive
        _safe_rollback(conn)
        return {"ok": False, "error": f"remember failed: {exc}"}
    out = {"ok": True, "topic": topic}
    if anchors:
        out["anchors"] = stored_anchors
    return out


def recall_by_anchor(
    conn: sqlite3.Connection,
    anchors: dict[str, str],
    *,
    limit: int = 3,
    workspace: Path | str | None = None,
) -> list[dict]:
    """Findings anchored to any of *anchors*.

    The lookup a caller runs when something just happened — a file was
    opened, a command ran, an error came back — rather than when someone
    thought to search. Never raises: an unbuilt graph returns nothing.
    """
    from ken.findings_graph import ensure_finding_graph, find_by_anchor

    try:
        ensure_finding_graph(conn)
    except Exception:  # pragma: no cover - defensive
        return []
    active_ws = normalize_workspace(workspace)
    fetch_limit = max(limit * 4, limit + 10) if active_ws is not None else limit
    hits = find_by_anchor(conn, anchors, limit=fetch_limit)
    if active_ws is not None and hits:
        has_ws = _has_workspace_column(conn)
        filtered: list[dict] = []
        for hit in hits:
            if has_ws:
                row = conn.execute(
                    "SELECT id, workspace FROM cr_findings WHERE topic = ?",
                    (hit["topic"],),
                ).fetchone()
                fid = int(row["id"]) if row is not None else None
                row_ws = row["workspace"] if row is not None else None
            else:
                row = conn.execute(
                    "SELECT id FROM cr_findings WHERE topic = ?",
                    (hit["topic"],),
                ).fetchone()
                fid = int(row["id"]) if row is not None else None
                row_ws = None
            if _row_matches_workspace(conn, fid, row_ws, active_ws):
                filtered.append(hit)
                if len(filtered) >= max(1, limit):
                    break
        hits = filtered
    from ken.knowledge.records import enrich

    return enrich(
        conn,
        hits,
        root=Path(active_ws) if active_ws is not None else None,
    )


def forget(conn: sqlite3.Connection, topic: str) -> dict:
    """Delete a saved finding by exact topic.

    The FK cascade removes the finding's graph refs + edges; we then recompute
    the remaining edges so IDF-weighted couplings stay consistent.
    """
    topic = topic.strip()
    if not topic:
        return {"ok": False, "error": "topic must be non-empty"}

    from ken.findings_graph import apply_forget, ensure_finding_graph, graph_enabled

    enabled = False
    try:
        ensure_finding_graph(conn)
        enabled = graph_enabled(conn)
    except Exception:  # pragma: no cover - defensive
        enabled = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("DELETE FROM cr_findings WHERE topic = ?", (topic,))
        deleted = int(cur.rowcount if cur.rowcount is not None else 0)
        if enabled and deleted:
            apply_forget(conn)
        conn.execute("COMMIT")
    except Exception as exc:  # pragma: no cover - defensive
        _safe_rollback(conn)
        return {"ok": False, "error": f"forget failed: {exc}"}
    return {"ok": deleted > 0, "topic": topic, "deleted": deleted}


def _safe_rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except Exception:  # pragma: no cover - nothing to roll back
        pass


def list_findings(
    conn: sqlite3.Connection,
    *,
    limit: int = 20,
    tag: str | None = None,
    workspace: Path | str | None = None,
) -> list[dict]:
    """Return recent findings, optionally filtered by tag and workspace."""
    active_ws = normalize_workspace(workspace)
    has_ws = _has_workspace_column(conn)
    ws_col = ", workspace" if has_ws else ""
    if active_ws is not None and has_ws:
        rows = conn.execute(
            f"""
            SELECT id, topic, content, tags, created_at, updated_at{ws_col}
            FROM cr_findings
            WHERE workspace IS NULL OR workspace = '' OR workspace = ?
            ORDER BY updated_at DESC, topic
            """,
            (active_ws,),
        ).fetchall()
    else:
        rows = conn.execute(
            f"""
            SELECT id, topic, content, tags, created_at, updated_at{ws_col}
            FROM cr_findings
            ORDER BY updated_at DESC, topic
            """,
        ).fetchall()
    out: list[dict] = []
    wanted = tag.strip() if isinstance(tag, str) and tag.strip() else None
    cap = max(1, limit)
    for r in rows:
        row_ws = r["workspace"] if has_ws else None
        if not _row_matches_workspace(conn, int(r["id"]), row_ws, active_ws):
            continue
        tags = json.loads(r["tags"] or "[]")
        if wanted is not None and wanted not in tags:
            continue
        out.append(_finding_row_to_dict(r, tags=tags))
        if len(out) >= cap:
            break
    from ken.knowledge.records import enrich

    return enrich(conn, out, root=Path(active_ws) if active_ws is not None else None)


def recall(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 5,
    *,
    min_score: float | None = DEFAULT_RECALL_MIN_SCORE,
    workspace: Path | str | None = None,
) -> list[dict]:
    """Search saved findings within the connected project's embedding space."""
    configure_for_project(conn)
    q = get_embedder().embed_query(query)
    active_ws = normalize_workspace(workspace)
    has_ws = _has_workspace_column(conn)
    ws_col = ", workspace" if has_ws else ""
    if active_ws is not None and has_ws:
        rows = conn.execute(
            f"SELECT id, topic, content, tags, embedding, created_at, updated_at{ws_col} "
            "FROM cr_findings "
            "WHERE embedding IS NOT NULL AND (workspace IS NULL OR workspace = '' OR workspace = ?)",
            (active_ws,),
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT id, topic, content, tags, embedding, created_at, updated_at{ws_col} "
            "FROM cr_findings WHERE embedding IS NOT NULL"
        ).fetchall()
    if active_ws is not None:
        rows = [
            r
            for r in rows
            if _row_matches_workspace(
                conn, int(r["id"]), r["workspace"] if has_ws else None, active_ws
            )
        ]
    if not rows:
        return []
    # Findings written by an earlier model are skipped rather than compared
    # across vector spaces; an entirely stale table raises with the fix named.
    mat, kept = stack_embeddings([r["embedding"] for r in rows], dim=int(q.shape[0]))
    if not kept:
        return []
    sims = cosine_against(q, mat)
    min_score = 0.0 if min_score is None else max(0.0, float(min_score))
    ranked = [
        (score, row)
        for score, row in sorted(
            ((float(s), rows[i]) for s, i in zip(sims.tolist(), kept)),
            key=lambda x: x[0],
            reverse=True,
        )
        if score >= min_score
    ][: max(1, limit)]
    from ken.knowledge.records import enrich

    return enrich(
        conn,
        [
            {
                **_finding_row_to_dict(r),
                "score": round(float(score), 3),
                "score_kind": "cosine_similarity",
                "min_score": min_score,
            }
            for score, r in ranked
        ],
        root=Path(active_ws) if active_ws is not None else None,
    )


def format_recall_hits(hits: list[dict]) -> str:
    lines: list[str] = []
    for hit in hits:
        tags = hit.get("tags") or []
        suffix = f" [{' '.join(tags)}]" if tags else ""
        meta = []
        if hit.get("type"):
            meta.append(str(hit["type"]))
        if hit.get("updated_at"):
            meta.append(f"updated {hit['updated_at']}")
        if hit.get("validity"):
            meta.append(f"dependencies: {hit['validity']['state']}")
        meta_text = f" ({'; '.join(meta)})" if meta else ""
        lines.append(f"{hit['score']:.3f}  {hit['topic']}{suffix}{meta_text}")
        lines.append(f"       {hit['content']}")
    return "\n".join(lines)


def _finding_row_to_dict(
    row: sqlite3.Row,
    *,
    tags: list[str] | None = None,
) -> dict:
    parsed_tags = json.loads(row["tags"] or "[]") if tags is None else tags
    kind, type_source = _finding_kind(parsed_tags)
    out = {
        "topic": row["topic"],
        "content": row["content"],
        "tags": parsed_tags,
        "type": kind,
        "type_source": type_source,
        "created_at": _ms_to_iso(int(row["created_at"])),
        "updated_at": _ms_to_iso(int(row["updated_at"])),
    }
    if "workspace" in row.keys() and row["workspace"]:
        out["workspace"] = row["workspace"]
    return out


def _ms_to_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _finding_kind(tags: list[str]) -> tuple[str, str]:
    normalized = [tag.strip().lower() for tag in tags if isinstance(tag, str)]
    for prefix in ("kind:", "type:"):
        for tag in normalized:
            if tag.startswith(prefix):
                kind = tag.split(":", 1)[1]
                if kind in FINDING_KINDS:
                    return kind, "explicit"

    legacy = set(normalized)
    if "ken-rule" in legacy:
        return "persistent_rule", "legacy_tag"
    if {"negative-result", "bugfix"} & legacy:
        return "experimental_finding", "legacy_tag"
    if {"hypothesis", "research"} & legacy:
        return "hypothesis", "legacy_tag"
    return "finding", "default"
