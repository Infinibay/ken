"""Regression tests for Lean-verified --embed reductions and bulk SQLite optimizations."""
from __future__ import annotations

import hashlib
from collections import Counter
from pathlib import Path

import numpy as np
import pytest
from model2vec import StaticModel
from tokenizers import Tokenizer, models, pre_tokenizers

from ken.db import connect, init_schema
from ken.indexer import index_files
from ken.retrieval.model import EntityKey, Passage, Span
from ken.retrieval.profile import EncoderSpec, RetrievalProfile
from ken.retrieval.representations import (
    _bounded_and_composed_static_views,
    bounded_passage_text,
    bounded_passage_texts,
)
from ken.retrieval.tokenization import code_token_counts, code_tokens


def test_code_token_counts_matches_counter_code_tokens():
    samples = [
        "",
        "   \n\t  ",
        "def parse_http_headers(request_id, request_id): return parseHTTPHeaders(request_id)",
        "COOKIE_JAR_CONFLICT cookie_jar_conflict clearAuth clearAuth",
        "café naïve résumé \ufb01le_name HTTP2Server",  # Unicode NFKC ligature + accents
        "x = a.b_c$d/e-f + a.b_c$d/e-f",
    ]
    for text in samples:
        expected = Counter(code_tokens(text))
        total, pairs = code_token_counts(text)
        assert total == sum(expected.values())
        assert pairs == sorted(expected.items())


def test_compositional_static_views_match_scalar_bounded_and_native_encode(tmp_path):
    from ken.embedder.model2vec_backend import RegisteredStaticEncoder

    vocab = {
        "[UNK]": 0,
        "source": 1,
        ":": 2,
        "documentation": 3,
        "function": 4,
        "alpha": 5,
        "beta": 6,
        "gamma": 7,
        "delta": 8,
        "return": 9,
        "a": 10,
        ".": 11,
        "py": 12,
    }
    tok = Tokenizer(models.WordPiece(vocab, unk_token="[UNK]"))
    tok.pre_tokenizer = pre_tokenizers.BertPreTokenizer()
    rng = np.random.default_rng(42)
    weights = rng.standard_normal((len(vocab), 8)).astype(np.float32)
    weights[0] = 0.0  # UNK

    snapshot = tmp_path / ("c" * 40)
    StaticModel(weights, tok, normalize=True).save_pretrained(snapshot)
    record = {
        "model_id": "test/compositional-wp",
        "revision": snapshot.name,
        "license": "mit",
        "artifacts": {
            name: {
                "bytes": (snapshot / name).stat().st_size,
                "sha256": hashlib.sha256((snapshot / name).read_bytes()).hexdigest(),
            }
            for name in ("config.json", "model.safetensors", "modules.json", "tokenizer.json")
        },
    }
    encoder = RegisteredStaticEncoder(snapshot, record)
    assert encoder.is_newline_compositional is True

    spec = EncoderSpec("test/compositional-wp", "c" * 40, "provided", sequence_length=64)
    profile = RetrievalProfile(spec, spec, max_tokens=20)
    passages = [
        Passage(
            EntityKey("a.py", "function", "alpha"),
            Span(1, 4),
            {
                "identity": "function alpha",
                "path": "a.py",
                "signature": "alpha beta",
                "body": "return alpha beta gamma",
                "documentation": "delta alpha",
            },
            "h1",
            Span(1, 4),
            "python",
            "implementation",
            None,
        ),
        Passage(
            EntityKey("a.py", "function", "beta"),
            Span(5, 30),
            {
                "identity": "function beta " + " ".join(["alpha"] * 30),
                "path": "a.py",
                "signature": " ".join(["gamma"] * 30),
                "body": " ".join(["delta", "alpha", "beta", "gamma"] * 20),
                "documentation": " ".join(["alpha", "delta"] * 40),
            },
            "h1",
            Span(5, 30),
            "python",
            "implementation",
            None,
        ),
        Passage(
            EntityKey("a.py", "function", "gamma"),
            Span(31, 33),
            {
                "identity": "function gamma",
                "path": "a.py",
                "signature": "gamma",
                "body": "return delta",
                "documentation": "",
            },
            "h1",
            Span(31, 33),
            "python",
            "implementation",
            None,
        ),
    ]

    composed = _bounded_and_composed_static_views(passages, profile, encoder)
    for view in ("identity", "behavior"):
        expected_texts = [bounded_passage_text(p, view, profile, encoder) for p in passages]
        batched_texts = bounded_passage_texts(passages, view, profile, encoder)
        composed_texts, composed_vecs = composed[view]
        assert batched_texts == expected_texts
        assert composed_texts == expected_texts
        expected_vecs = encoder.embed_passages(expected_texts)
        for ev, cv in zip(expected_vecs, composed_vecs, strict=True):
            np.testing.assert_allclose(cv, ev, atol=1e-6)


def test_bulk_index_restores_terms_index_and_serves_lexical_queries(tmp_path):
    from ken.retrieval.lexical import lexical_candidates
    from ken.retrieval.model import SearchRequest

    rels: list[Path] = []
    for i in range(70):
        rel = Path(f"mod_{i:02d}.py")
        (tmp_path / rel).write_text(
            f"def handler_{i}(payload):\n    return payload + {i}\n",
            encoding="utf-8",
        )
        rels.append(rel)
    (tmp_path / "mod_69.py").write_text(
        "def special_target_fn():\n    return 'UNIQUE_BULK_NEEDLE_TOKEN'\n",
        encoding="utf-8",
    )

    conn = connect(tmp_path / "index.db")
    try:
        init_schema(conn)
        stats = index_files(conn, tmp_path, rels)
        assert stats.parsed == 70
        idx_row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_ci_passage_terms_term'"
        ).fetchone()
        assert idx_row is not None
        hits = lexical_candidates(conn, SearchRequest("UNIQUE_BULK_NEEDLE_TOKEN"))
        assert hits and hits[0].entity.qualname == "special_target_fn"
        assert conn.execute("SELECT COUNT(*) FROM ci_term_postings WHERE segment_id=0").fetchone()[0] > 0
        assert conn.execute("SELECT COUNT(*) FROM ci_passage_terms").fetchone()[0] == 0

        # Editing a file originally in bulk segment 0 must immediately hide its old terms
        # via live-passage filtering and surface the new terms in its incremental segment.
        (tmp_path / "mod_69.py").write_text(
            "def special_target_fn():\n    return 'FRESH_ALPHA_MARKER'\n",
            encoding="utf-8",
        )
        index_files(conn, tmp_path, [Path("mod_69.py")])
        assert not lexical_candidates(conn, SearchRequest("UNIQUE_BULK_NEEDLE_TOKEN"))
        updated = lexical_candidates(conn, SearchRequest("FRESH_ALPHA_MARKER"))
        assert updated and updated[0].entity.qualname == "special_target_fn"

        # Deleting the file removes its incremental segment and hides all hits.
        from ken.indexer import delete_file

        assert delete_file(conn, "mod_69.py") is True
        assert not lexical_candidates(conn, SearchRequest("FRESH_ALPHA_MARKER"))
    finally:
        conn.close()


def test_compact_postings_match_legacy_bm25f_scores_exactly(tmp_path):
    from ken.retrieval.lexical import lexical_candidates
    from ken.retrieval.model import SearchRequest
    from ken.retrieval.storage import POSTING_FIELDS

    (tmp_path / "a.py").write_text(
        "def parse_token(stream):\n    '''Parse token from stream.'''\n    return stream.read()\n",
        encoding="utf-8",
    )
    (tmp_path / "b.py").write_text(
        "def emit_token(buf):\n    return buf + 'token'\n",
        encoding="utf-8",
    )
    conn = connect(tmp_path / "index.db")
    try:
        init_schema(conn)
        index_files(conn, tmp_path, [Path("a.py"), Path("b.py")])
        compact_hits = lexical_candidates(conn, SearchRequest("parse token stream"))
        assert len(compact_hits) == 2

        # Convert compact postings into legacy ci_passage_terms and clear ci_term_postings
        # to assert bit-exact BM25F parity between both storage paths.
        with conn:
            for term, raw in conn.execute("SELECT term, postings FROM ci_term_postings").fetchall():
                arr = np.frombuffer(raw, dtype="<u4").reshape(-1, 2)
                for pid, packed in arr.tolist():
                    conn.execute(
                        "INSERT INTO ci_passage_terms(passage_id,field,term,tf) VALUES (?,?,?,?)",
                        (int(pid), POSTING_FIELDS[packed & 7], term, packed >> 3),
                    )
            conn.execute("DELETE FROM ci_term_postings")
        legacy_hits = lexical_candidates(conn, SearchRequest("parse token stream"))
        assert [(h.entity, round(h.signals["bm25f"], 12)) for h in compact_hits] == [
            (h.entity, round(h.signals["bm25f"], 12)) for h in legacy_hits
        ]
    finally:
        conn.close()


def test_on_demand_contextual_cascade_scores_only_shortlist_and_separates_tail(tmp_path):
    from ken.retrieval.context_preparation import OnDemandContextualRetriever
    from ken.retrieval.model import Candidate, EntityKey, Passage, Span
    from ken.retrieval.piece_catalog import SourceCatalog
    from ken.retrieval.profile import EncoderSpec

    encoded_batches: list[list[str]] = []

    class FakeContextEncoder:
        spec = EncoderSpec("fake/context", "b" * 40, "provided", dtype="float32")

        def embed_query(self, text: str) -> np.ndarray:
            v = np.zeros(768, dtype=np.float32)
            v[0] = 1.0
            return v

        def embed_passages(self, texts: list[str]) -> list[np.ndarray]:
            encoded_batches.append(list(texts))
            out = []
            for idx, _ in enumerate(texts):
                v = np.zeros(768, dtype=np.float32)
                v[0] = 0.8 + 0.01 * (idx % 5)
                v[1] = float(np.sqrt(max(1e-6, 1.0 - v[0] ** 2)))
                out.append(v)
            return out

    import hashlib

    owners: dict[EntityKey, tuple[Passage, ...]] = {}
    cands: list[Candidate] = []
    for i in range(16):
        rel = f"f{i}.py"
        src = f"def fn_{i}():\n    return {i}\n"
        (tmp_path / rel).write_text(src, encoding="utf-8")
        src_hash = hashlib.sha256(src.encode("utf-8")).hexdigest()
        key = EntityKey(rel, "function", f"fn_{i}")
        p = Passage(
            key,
            Span(1, 2),
            {
                "identity": f"function fn_{i}",
                "path": rel,
                "signature": f"def fn_{i}():",
                "body": f"def fn_{i}():\n    return {i}",
                "documentation": f"doc {i}",
            },
            src_hash,
            Span(1, 2),
            "python",
            "definition",
            None,
        )
        owners[key] = (p,)
        cands.append(Candidate(key, [p], {"rrf": 1.0 / (60 + i)}))

    catalog = SourceCatalog(tmp_path, owners)
    # Selector prefers indices 15, 14, 13 (reverse order); indices 8..12 stay in the unscored tail.
    retriever = OnDemandContextualRetriever(
        FakeContextEncoder(),  # type: ignore[arg-type]
        catalog,
        tmp_path / "ctx",
        max_candidates=3,
        selector=lambda cs, k: [15, 14, 13, 12, 11],
    )
    scores = retriever.score("q", "q", owners, generation=1, policy=None)
    scores.enrich(cands)

    assert encoded_batches
    # 3 shortlisted + 8 RRF guard = 11 owners encoded, 5 tail owners skipped.
    assert len(encoded_batches[0]) <= 11 * 3
    scored_vals = [cands[i].signals["cosine_code"] for i in (15, 14, 13)]
    tail_vals = [cands[i].signals["cosine_code"] for i in range(8, 13)]
    assert min(scored_vals) > max(tail_vals)
    assert all("cosine_code_original" in c.signals for c in cands)
    assert all("cosine_view_contract_original" in c.signals for c in cands)
