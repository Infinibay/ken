"""Share the fixed search models across projects, loading heavyweight sessions lazily."""
from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib import resources

from ken.embedder.contextual_onnx import ContextEncoder, code_context_model
from ken.embedder.model2vec_backend import Model2VecEmbedder, RegisteredStaticEncoder, potion_assets
from ken.retrieval.neural_assets import default_reranker
from ken.retrieval.neural_reranker import ONNXReranker
from ken.retrieval.numeric_ranker import NumericRanker
from ken.retrieval.owner_ranking import EvidenceReranker
from ken.retrieval.piece_ranking import PieceReranker
from ken.retrieval.profile import ContextualRetrieval, EvidenceRanking, RetrievalProfile, potion_profile
from ken.retrieval.source_views import SOURCE_VIEW_PROJECTION
from ken.retrieval.translation_preparation import default_query_expansion


@dataclass(frozen=True)
class SearchResources:
    words: RegisteredStaticEncoder
    context: ContextEncoder
    owner_ranker: EvidenceReranker
    piece_ranker: PieceReranker
    neural: ONNXReranker
    profile: RetrievalProfile


def default_static_words() -> RegisteredStaticEncoder:
    """Return the pinned static Model2Vec encoder, reusing the embedder singleton."""
    from ken.embedder import POTION_MODEL, _singleton, _singleton_model

    assets = potion_assets()
    if (
        _singleton_model == POTION_MODEL
        and isinstance(_singleton, Model2VecEmbedder)
        and _singleton.assets == assets
    ):
        static = _singleton
    else:
        static = Model2VecEmbedder(assets)
    return static.registered


@lru_cache(maxsize=1)
def _verified_native_fingerprint() -> str:
    """Verify the bundled native ranker payload SHA-256 without parsing 2,560 JSON trees."""
    directory = resources.files('ken.retrieval').joinpath('data')
    registry = json.loads(directory.joinpath('production-rank-models.json').read_text())
    record = registry['native']
    raw = gzip.decompress(directory.joinpath(record['file']).read_bytes())
    digest = hashlib.sha256(raw).hexdigest()
    if digest != record['fingerprint']:
        # Fall back to canonical parse in case of non-canonical formatting.
        model = NumericRanker.from_dict(json.loads(raw))
        if model.fingerprint != record['fingerprint']:
            raise ValueError('bundled production ranking model identity mismatch')
    return str(record['fingerprint'])


def default_best_profile(words: RegisteredStaticEncoder, context: ContextEncoder) -> RetrievalProfile:
    """Construct the pinned best-search profile without parsing the GBDT forests."""
    expansion = default_query_expansion()
    view_model = replace(context.model, document_projection=SOURCE_VIEW_PROJECTION).spec
    return replace(
        potion_profile(),
        contextual=ContextualRetrieval(context.spec, view_model=view_model),
        evidence=EvidenceRanking(
            _verified_native_fingerprint(),
            words.spec,
            expansion.revision,
            feature_version=3,
            evidence_version=3,
        ),
    )


def load_rank_models() -> tuple[NumericRanker, NumericRanker]:
    """Portable generic models; no validation-fold or repository-name selection."""
    directory = resources.files('ken.retrieval').joinpath('data')
    registry = json.loads(directory.joinpath('production-rank-models.json').read_text())
    models = []
    for role in ('native', 'piece'):
        record = registry[role]
        data = gzip.decompress(directory.joinpath(record['file']).read_bytes())
        raw_digest = hashlib.sha256(data).hexdigest()
        model = NumericRanker.from_dict(json.loads(data))
        if raw_digest == record['fingerprint']:
            # Canonical bytes already match the expected SHA-256; avoid re-serializing all trees.
            model.__dict__['fingerprint'] = raw_digest
        elif model.fingerprint != record['fingerprint']:
            raise ValueError('bundled production ranking model identity mismatch')
        models.append(model)
    return models[0], models[1]


@lru_cache(maxsize=1)
def default_resources() -> SearchResources:
    words = default_static_words()
    context = ContextEncoder(code_context_model())
    native, piece = load_rank_models()
    expansion = default_query_expansion()
    owner_ranker = EvidenceReranker(native, words, expand_query=expansion,
                                    expansion_revision=expansion.revision)
    view_model = replace(context.model, document_projection=SOURCE_VIEW_PROJECTION).spec
    profile = replace(potion_profile(),
        contextual=ContextualRetrieval(context.spec, view_model=view_model),
        evidence=EvidenceRanking(native.fingerprint, words.spec, expansion.revision,
                                 feature_version=3, evidence_version=3))
    return SearchResources(words, context, owner_ranker,
        PieceReranker(piece, words, stem_words=owner_ranker.stem_words), default_reranker(), profile)
