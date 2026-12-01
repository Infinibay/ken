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
        "def special_needle_fn():\n    return 'UNIQUE_BULK_NEEDLE_TOKEN'\n",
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
        assert hits and hits[0].entity.qualname == "special_needle_fn"
    finally:
        conn.close()
