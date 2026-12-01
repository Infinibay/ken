"""The shared default search path: prepare source, rank owners, rank requested pieces."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from ken.embedder.contextual_onnx import ContextEncoder, code_context_model
from ken.model_assets import ModelPreparationError
from ken.retrieval.best_resources import (
    SearchResources,
    default_best_profile,
    default_resources,
    default_static_words,
)
from ken.retrieval.candidates import exact_candidates, owner_descriptions, owner_passages, retrieve_contextual
from ken.retrieval.context_preparation import OnDemandContextualRetriever, prepare_context
from ken.retrieval.contextual import ContextualRetriever
from ken.retrieval.embedding_store import IndexVersionError, retrieval_snapshot
from ken.retrieval.indexing import index_project, source_policy_key
from ken.retrieval.intent import requested_piece_kind
from ken.retrieval.model import EntityKey, Passage, SearchRequest, SearchResponse
from ken.retrieval.piece_cards import build_piece_cards
from ken.retrieval.piece_catalog import SourceCatalog, SYMBOL_KINDS
from ken.retrieval.piece_search import PieceSearch, present_cards
from ken.retrieval.presentation import present
from ken.retrieval.profile import RetrievalProfile, active_profile, potion_profile
from ken.retrieval.ranking import rank_candidates
from ken.retrieval.representations import index_embeddings
from ken.retrieval.storage import generation, source_extractor_current


@dataclass
class PreparedProject:
    generation: int
    context: ContextualRetriever
    pieces: PieceSearch


_projects: OrderedDict[tuple[str, str, int, str], PreparedProject] = OrderedDict()
_lock = threading.RLock()
_DELTA_REFRESH_MAX_MISSING = 64


def _progressive_marker(root: Path) -> Path:
    return root / '.ken' / 'search-context' / 'progressive.json'


def _spawn_background_contextual_prepare(root: Path) -> bool:
    """Launch a detached process to finish full-repo contextual preparation on CPU."""
    try:
        subprocess.Popen(
            [sys.executable, "-m", "ken.cli", "retrieval", "prepare", "--path", str(root), "--wait"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


def _projection_current(conn: sqlite3.Connection) -> bool:
    profile = potion_profile()
    stored = conn.execute("SELECT value FROM meta WHERE key='retrieval_profile_fingerprint'").fetchone()
    return bool(stored and stored[0] == profile.fingerprint and active_profile(conn) == profile
                and source_extractor_current(conn))


def _passages_current_on_disk(conn: sqlite3.Connection, root: Path, profile: RetrievalProfile) -> bool:
    """True when every indexed file already has current passages for *profile* and unchanged mtime."""
    expected = source_policy_key(profile)
    rows = conn.execute(
        "SELECT f.path, f.mtime, r.extractor_version, r.tokenizer_version, r.max_tokens "
        "FROM ci_files f LEFT JOIN ci_retrieval_files r ON r.file_id = f.id"
    ).fetchall()
    if not rows:
        return False
    for path_str, mtime, ext_ver, tok_ver, max_tok in rows:
        if (ext_ver, tok_ver, max_tok) != expected:
            return False
        try:
            if (root / path_str).stat().st_mtime_ns != mtime:
                return False
        except OSError:
            return False
    return True


def _projection(conn: sqlite3.Connection, root: Path, resources: SearchResources | None = None, *,
                words=None) -> None:
    if _projection_current(conn):
        return
    profile = potion_profile()
    if words is not None:
        encoder = words
    else:
        assert resources is not None
        encoder = resources.words
    encoders = {'identity': encoder, 'behavior': encoder}
    if _passages_current_on_disk(conn, root, profile):
        index_embeddings(conn, profile, encoders=encoders)
        return
    files = [Path(r[0]) for r in conn.execute('SELECT path FROM ci_files ORDER BY path')]
    index_project(conn, root, files, profile=profile, encoders=encoders)


def _source_catalog(conn: sqlite3.Connection, root: Path,
                    owners: Mapping[EntityKey, tuple[Passage, ...]]) -> SourceCatalog:
    """Reuse generation-bound source, or validate before preparing any models/index."""
    database = str(conn.execute('PRAGMA database_list').fetchone()[2])
    source_key = (str(root.resolve()), database, generation(conn))
    for key, project in reversed(_projects.items()):
        if key[:3] == source_key:
            return project.pieces.catalog
    return SourceCatalog(root, owners)


def _prepared(conn: sqlite3.Connection, root: Path, resources: SearchResources, *,
              catalog: SourceCatalog | None = None, build: bool = False,
              max_build_missing: int | None = None,
              progress: Callable[[str], None] | None = None) -> PreparedProject:
    database = str(conn.execute('PRAGMA database_list').fetchone()[2])
    key = (str(root.resolve()), database, generation(conn), resources.profile.fingerprint)
    if key in _projects:
        _projects.move_to_end(key)
        return _projects[key]
    catalog = catalog if catalog is not None else SourceCatalog(root, owner_passages(conn))
    context = prepare_context(
        catalog,
        key[2],
        resources.context,
        root / '.ken' / 'search-context',
        build=build,
        eager_views=False,
        max_build_missing=max_build_missing,
        progress=progress,
    )
    project = PreparedProject(key[2], context, PieceSearch(catalog, resources.piece_ranker, resources.neural))
    _projects[key] = project
    while len(_projects) > 2:
        _projects.popitem(last=False)
    return project


def search_best(conn: sqlite3.Connection, root: Path, request: SearchRequest) -> SearchResponse:
    """Use the complete generic engine by default, retaining cold exact lookups.

    Model preparation happens once; project source snapshots are generation-bound.
    Serial access bounds temporary memory and shares lazy model sessions across
    MCP requests/projects. Explicit legacy search remains a separate public mode.
    """
    root = Path(root).resolve()
    with _lock:
        with retrieval_snapshot(conn):
            owners = owner_passages(conn)
            if not owners:
                if conn.execute('SELECT 1 FROM ci_files f WHERE NOT EXISTS '
                        '(SELECT 1 FROM ci_retrieval_files r WHERE r.file_id=f.id) LIMIT 1').fetchone():
                    raise ModelPreparationError('Source passages have not been prepared.')
                return SearchResponse(request.query, [], 'best-empty-source-v1')
            exact = exact_candidates(conn, request)
            if len(exact) == 1:
                key = exact[0].entity
                kind = requested_piece_kind(request)
                if request.piece_kind is None and request.target != 'file' and kind == 'symbol' and key.kind == 'class':
                    kind = 'class'
                    request = replace(request, piece_kind=kind)
                matches = rank_candidates(request, exact)
                # Preserve exact enum/struct/interface declarations supported by
                # older lookup; behavioral class eligibility is unchanged.
                if kind == 'symbol' and key.kind not in SYMBOL_KINDS:
                    return present(matches, root, request, profile_version='best-exact-source-v1')
                catalog = SourceCatalog(root, {k: ps for k, ps in owners.items() if k.path == key.path})
                cards = build_piece_cards(matches, kind, request.query, catalog)
                return present_cards(cards, request, catalog, profile_version='best-exact-source-v1')
            catalog = _source_catalog(conn, root, owners)
            snapshots = root/'.ken'/'search-context'/'snapshots'
            has_snapshot = any(
                not path.parent.name.startswith('prepare-')
                for path in snapshots.glob('*/manifest.json')
            )
            has_progressive = _progressive_marker(root).is_file()
            if not _projection_current(conn) or (not has_snapshot and not has_progressive):
                raise ModelPreparationError('Full semantic search has not been prepared for this project.')
            resources = default_resources()
            context_runtime: ContextualRetriever | OnDemandContextualRetriever
            pieces: PieceSearch
            expanded_box: list[str] = [request.query]
            cached_prerank: list[tuple[list, dict, object] | None] = [None]

            def _expand_and_record(q: str) -> str:
                out = resources.owner_ranker.prepare_query(q)
                expanded_box[0] = out
                return out

            def _select_for_cascade(cands: list, _limit: int) -> list[int]:
                descs = owner_descriptions(conn, cands)
                ev_mat, order = resources.owner_ranker.prerank_static(
                    request, cands, descs, expanded_query=expanded_box[0]
                )
                cached_prerank[0] = (cands, descs, ev_mat)
                return order

            if has_snapshot:
                try:
                    project = _prepared(
                        conn, root, resources, catalog=catalog,
                        max_build_missing=_DELTA_REFRESH_MAX_MISSING,
                    )
                    context_runtime = project.context
                    pieces = project.pieces
                except ModelPreparationError:
                    if not has_progressive:
                        raise
                    context_runtime = OnDemandContextualRetriever(
                        resources.context,
                        catalog,
                        root / '.ken' / 'search-context',
                        selector=_select_for_cascade,
                    )
                    pieces = PieceSearch(catalog, resources.piece_ranker, resources.neural)
            else:
                context_runtime = OnDemandContextualRetriever(
                    resources.context,
                    catalog,
                    root / '.ken' / 'search-context',
                    selector=_select_for_cascade,
                )
                pieces = PieceSearch(catalog, resources.piece_ranker, resources.neural)
            candidates, expanded = retrieve_contextual(conn, root, request, resources.profile,
                runtime=context_runtime, expand_query=_expand_and_record,
                encoders={'identity': resources.words, 'behavior': resources.words})
            if cached_prerank[0] is not None and cached_prerank[0][0] is candidates:
                _, descs, precomputed_ev = cached_prerank[0]
            else:
                descs = owner_descriptions(conn, candidates)
                precomputed_ev = None
            matches = resources.owner_ranker.rank(
                request,
                candidates,
                descs,
                expanded_query=expanded,
                evidence_version=3,
                precomputed_evidence=precomputed_ev,
            )
            return pieces.search(request, matches, expanded_query=expanded,
                profile_version=resources.profile.fingerprint,
                exact=len(candidates)==1 and bool(candidates[0].signals.get('exact')))


def prepare_best(conn: sqlite3.Connection, root: Path, *,
                 progress: Callable[[str], None] | None = None,
                 background_contextual: bool = False) -> dict[str, str | int]:
    """Explicit setup keeps model/index preparation separate from query latency."""
    root = Path(root).resolve()
    with _lock:
        files = int(conn.execute('SELECT COUNT(*) FROM ci_files').fetchone()[0])
        if not files:
            return {'indexed_files': 0, 'owners': 0}
        if background_contextual:
            # Lightweight CPU path: avoid parsing 3,840 GBDT trees or launching a
            # multi-minute 100%-CPU background transformer pass when on-demand
            # two-stage contextual cascade serves queries in ~1s.
            context_probe = ContextEncoder(code_context_model())
            if not context_probe.uses_gpu:
                if progress:
                    progress("Checking source projections and reusable lexical vectors.")
                words = default_static_words()
                _projection(conn, root, words=words)
                ctx_dir = root / '.ken' / 'search-context'
                snapshots_dir = ctx_dir / 'snapshots'
                has_existing_snapshot = (
                    snapshots_dir.is_dir()
                    and any(
                        not path.parent.name.startswith('prepare-')
                        for path in snapshots_dir.glob('*/manifest.json')
                    )
                )
                want_bg = os.environ.get('KEN_BACKGROUND_CONTEXTUAL', '').strip().lower() in {
                    '1', 'true', 'yes', 'on'
                }
                if not has_existing_snapshot:
                    owner_count = int(
                        conn.execute(
                            'SELECT COUNT(*) FROM (SELECT DISTINCT file_id, symbol_id FROM ci_passages)'
                        ).fetchone()[0]
                    )
                    marker = _progressive_marker(root)
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.write_text(
                        json.dumps({'mode': 'on_demand', 'generation': generation(conn)}),
                        encoding='utf-8',
                    )
                    spawned = _spawn_background_contextual_prepare(root) if want_bg else False
                    if progress:
                        if spawned:
                            progress(
                                "Phase 1 ready (static + BM25F). Full contextual embeddings are completing in the background."
                            )
                        else:
                            progress(
                                "Ready (static + BM25F + on-demand contextual cascade). "
                                "Run `ken retrieval prepare --wait` to precompute full-repo contextual vectors."
                            )
                    return {
                        'indexed_files': files,
                        'owners': owner_count,
                        'profile_version': default_best_profile(words, context_probe).fingerprint,
                        'contextual_mode': 'background' if spawned else 'on_demand',
                    }
        if progress:
            progress("Loading the pinned search models.")
        resources = default_resources()
        if progress:
            progress("Checking source projections and reusable lexical vectors.")
        _projection(conn, root, resources)
        if background_contextual and not resources.context.uses_gpu:
            want_bg = os.environ.get('KEN_BACKGROUND_CONTEXTUAL', '').strip().lower() in {
                '1', 'true', 'yes', 'on'
            }
            with retrieval_snapshot(conn):
                owners_map = owner_passages(conn)
                catalog = _source_catalog(conn, root, owners_map)
                try:
                    project = _prepared(
                        conn, root, resources, catalog=catalog, build=False,
                        max_build_missing=_DELTA_REFRESH_MAX_MISSING,
                        progress=progress,
                    )
                    _progressive_marker(root).unlink(missing_ok=True)
                    return {
                        'indexed_files': files,
                        'owners': len(project.pieces.catalog.owners),
                        'profile_version': resources.profile.fingerprint,
                        'contextual_mode': 'ready',
                    }
                except ModelPreparationError:
                    pass
                marker = _progressive_marker(root)
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(
                    json.dumps({'mode': 'on_demand', 'generation': generation(conn)}),
                    encoding='utf-8',
                )
                spawned = _spawn_background_contextual_prepare(root) if want_bg else False
                if progress:
                    if spawned:
                        progress(
                            "Phase 1 ready (static + BM25F). Full contextual embeddings are completing in the background."
                        )
                    else:
                        progress(
                            "Ready (static + BM25F + on-demand contextual cascade). "
                            "Run `ken retrieval prepare --wait` to precompute full-repo contextual vectors."
                        )
                return {
                    'indexed_files': files,
                    'owners': len(catalog.owners),
                    'profile_version': resources.profile.fingerprint,
                    'contextual_mode': 'background' if spawned else 'on_demand',
                }
        if progress:
            progress("Preparing contextual source views.")
        with retrieval_snapshot(conn):
            project = _prepared(conn, root, resources, build=True, progress=progress)
        _progressive_marker(root).unlink(missing_ok=True)
        if progress:
            progress("Checking query expansion and reranking.")
        resources.owner_ranker.prepare_query('¿Dónde convierte un valor?')
        resources.neural.score('find a stored value', ['def get(key): return data[key]'])
        return {'indexed_files': files, 'owners': len(project.pieces.catalog.owners),
                'profile_version': resources.profile.fingerprint}
