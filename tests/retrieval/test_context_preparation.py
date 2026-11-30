from dataclasses import replace
import numpy as np
import pytest
from tests.test_context_encoder import contextual_model
from tests.retrieval.test_piece_catalog import source_owners


def test_source_preparation_uses_real_model_and_reuses_verified_vectors(contextual_model,source_owners,tmp_path):
    from ken.embedder.contextual_onnx import ContextModel,ContextEncoder
    from ken.model_assets import ModelAssets
    from ken.retrieval.context_preparation import prepare_context,ContextVectorCache
    from ken.retrieval.piece_catalog import SourceCatalog
    root,owners,_=source_owners;modelroot,record=contextual_model
    model=ContextModel(ModelAssets.from_dict(record),'find ','full-source-test')
    encoder=ContextEncoder(model,snapshot=modelroot)
    catalog=SourceCatalog(root,owners);cache=tmp_path/'cache'
    prepared=prepare_context(catalog,7,encoder,cache)
    assert set(prepared.vectors.owners)==set(owners)
    assert prepared.vectors.generation==7
    assert prepared.source_views.generation==7
    assert prepared.source_views.model!=encoder.spec
    assert isinstance(prepared.source_views.matrix,np.memmap)
    assert np.allclose(np.linalg.norm(prepared.vectors.matrix,axis=1),1)
    assert prepared.source_views.matrix.flags.writeable is False
    # A fresh encoder cannot load the removed artifact. Reuse needs no session.
    (modelroot/'onnx/model.onnx').unlink()
    cached=prepare_context(catalog,8,ContextEncoder(model,snapshot=modelroot),cache)
    assert cached.vectors.generation==8
    np.testing.assert_array_equal(cached.vectors.matrix,prepared.vectors.matrix)
    assert cached.source_views.rows.keys()=={'contract','implementation'}
    with ContextVectorCache(cache,encoder.spec) as store:
        assert store.count()>0


def test_corrupt_published_context_is_rejected_before_use(contextual_model,source_owners,tmp_path):
    from ken.embedder.contextual_onnx import ContextModel,ContextEncoder
    from ken.model_assets import ModelAssets
    from ken.retrieval.context_preparation import prepare_context
    from ken.retrieval.piece_catalog import SourceCatalog
    root,owners,_=source_owners;modelroot,record=contextual_model
    encoder=ContextEncoder(ContextModel(ModelAssets.from_dict(record),'find ','test'),snapshot=modelroot)
    cache=tmp_path/'cache';catalog=SourceCatalog(root,owners)
    prepare_context(catalog,7,encoder,cache)
    artifact=next(cache.glob('snapshots/*/views.npy'))
    artifact.write_bytes(b'corrupt')
    with pytest.raises(ValueError,match='context artifact'):
        prepare_context(catalog,7,encoder,cache)


def test_context_build_batches_cache_misses_and_reuses_unchanged_views(
        contextual_model, source_owners, tmp_path, monkeypatch):
    from ken.embedder.contextual_onnx import ContextEncoder, ContextModel
    from ken.model_assets import ModelAssets, ModelPreparationError
    from ken.retrieval.context_preparation import ContextVectorCache, prepare_context
    from ken.retrieval.piece_catalog import SourceCatalog

    root, owners, keys = source_owners
    modelroot, record = contextual_model
    encoder = ContextEncoder(ContextModel(ModelAssets.from_dict(record), "find ", "test"),
                             snapshot=modelroot)
    original = encoder.embed_passages
    batches = []
    writes = []

    def observe(texts):
        batches.append(len(texts))
        return original(texts)

    monkeypatch.setattr(encoder, "embed_passages", observe)
    put_many = ContextVectorCache.put_many

    def observe_write(cache, items):
        batch = list(items)
        writes.append(len(batch))
        return put_many(cache, batch)

    monkeypatch.setattr(ContextVectorCache, "put_many", observe_write)
    directory = tmp_path / "cache"
    catalog = SourceCatalog(root, owners)
    with pytest.raises(ModelPreparationError, match="contextual"):
        prepare_context(catalog, 7, encoder, directory, build=False)
    assert not directory.exists()
    progress = []
    first = prepare_context(catalog, 7, encoder, directory, progress=progress.append)
    assert batches and max(batches) > 1
    assert writes == batches
    assert progress and "0 reused" in progress[-1]

    batches.clear()
    writes.clear()
    # Removing an owner changes snapshot identity, but the remaining text is identical.
    without_helper = SourceCatalog(root, {key: value for key, value in owners.items()
                                        if key != keys["helper"]})
    with pytest.raises(ModelPreparationError, match="contextual"):
        prepare_context(without_helper, 8, encoder, directory, build=False)
    second = prepare_context(without_helper, 8, encoder, directory, progress=progress.append)
    assert not batches
    assert not writes
    assert "0 encoded" in progress[-1]
    assert second.vectors.generation == 8
    for index, key in enumerate(second.vectors.owners):
        np.testing.assert_array_equal(second.vectors.matrix[index],
                                      first.vectors.matrix[first.vectors.owners.index(key)])


def test_context_cache_get_many_chunks_large_lookups_and_parallel_matches_serial(
        contextual_model, source_owners, tmp_path, monkeypatch):
    from ken.embedder.contextual_onnx import ContextEncoder, ContextModel
    from ken.model_assets import ModelAssets
    from ken.retrieval.context_preparation import ContextVectorCache, prepare_context
    from ken.retrieval.piece_catalog import SourceCatalog

    root, owners, keys = source_owners
    # Ensure at least one owner has both documentation and implementation body so
    # full, contract, and implementation views are distinct (as in real code).
    helper_key = keys["helper"]
    helper_passage = owners[helper_key][0]
    rich_fields = {
        **helper_passage.fields,
        "documentation": "find red values quickly",
        "body": "def helper():\n    return 'red'\n",
    }
    owners = {
        **owners,
        helper_key: (replace(helper_passage, fields=rich_fields), *owners[helper_key][1:]),
    }
    modelroot, record = contextual_model
    model = ContextModel(ModelAssets.from_dict(record), "find ", "test")
    catalog = SourceCatalog(root, owners)

    monkeypatch.setenv("KEN_CONTEXT_WORKERS", "1")
    serial = prepare_context(catalog, 7, ContextEncoder(model, snapshot=modelroot), tmp_path / "serial")

    monkeypatch.setenv("KEN_CONTEXT_WORKERS", "4")
    parallel = prepare_context(catalog, 7, ContextEncoder(model, snapshot=modelroot), tmp_path / "parallel")

    assert serial.vectors.owners == parallel.vectors.owners
    np.testing.assert_array_equal(serial.vectors.matrix, parallel.vectors.matrix)
    np.testing.assert_array_equal(serial.source_views.matrix, parallel.source_views.matrix)

    # Verify get_many handles more than SQLite's parameter batch size.
    unit = np.zeros(768, dtype=np.float32)
    unit[0] = 1.0
    many = [f"item-{i}" for i in range(620)]
    with ContextVectorCache(tmp_path / "bulk", model.spec) as cache:
        cache.put_many((text, unit) for text in many)
        found = cache.get_many(many)
    assert len(found) == len(many)


def test_lazy_source_views_skip_upfront_view_encoding_and_match_eager_scores(
        contextual_model, source_owners, tmp_path, monkeypatch):
    from ken.embedder.contextual_onnx import ContextEncoder, ContextModel
    from ken.model_assets import ModelAssets
    from ken.retrieval.context_preparation import prepare_context
    from ken.retrieval.model import Candidate
    from ken.retrieval.piece_catalog import SourceCatalog
    from ken.retrieval.profile import ContextualRetrieval
    from ken.retrieval.source_views import LazySourceViewSnapshot, SOURCE_VIEW_PROJECTION

    root, owners, keys = source_owners
    # Ensure at least one owner has both documentation and implementation body so
    # full, contract, and implementation views are distinct (as in real code).
    helper_key = keys["helper"]
    helper_passage = owners[helper_key][0]
    rich_fields = {
        **helper_passage.fields,
        "documentation": "find red values quickly",
        "body": "def helper():\n    return 'red'\n",
    }
    owners = {
        **owners,
        helper_key: (replace(helper_passage, fields=rich_fields), *owners[helper_key][1:]),
    }
    modelroot, record = contextual_model
    model = ContextModel(ModelAssets.from_dict(record), "find ", "test")
    view_model = replace(model, document_projection=SOURCE_VIEW_PROJECTION).spec
    policy = ContextualRetrieval(model.spec, view_model=view_model)
    catalog = SourceCatalog(root, owners)

    eager_enc = ContextEncoder(model, snapshot=modelroot)
    eager_encoded: list[str] = []
    orig_eager = eager_enc.embed_passages
    monkeypatch.setattr(
        eager_enc, "embed_passages", lambda ts: (eager_encoded.extend(ts), orig_eager(ts))[1]
    )
    eager = prepare_context(catalog, 7, eager_enc, tmp_path / "eager", eager_views=True)

    lazy_enc = ContextEncoder(model, snapshot=modelroot)
    lazy_encoded: list[str] = []
    orig_lazy = lazy_enc.embed_passages
    monkeypatch.setattr(
        lazy_enc, "embed_passages", lambda ts: (lazy_encoded.extend(ts), orig_lazy(ts))[1]
    )
    lazy = prepare_context(catalog, 7, lazy_enc, tmp_path / "lazy", eager_views=False)

    assert isinstance(lazy.source_views, LazySourceViewSnapshot)
    assert len(lazy_encoded) < len(eager_encoded)
    np.testing.assert_array_equal(lazy.vectors.matrix, eager.vectors.matrix)

    # Enriching candidates lazily produces bit-for-bit identical signals to eager views.
    eager_scores = eager.score("red", "find red", owners, generation=7, policy=policy)
    lazy_scores = lazy.score("red", "find red", owners, generation=7, policy=policy)
    eager_cands = [Candidate(e, list(owners[e])) for e in owners]
    lazy_cands = [Candidate(e, list(owners[e])) for e in owners]
    eager_scores.enrich(eager_cands)
    lazy_scores.enrich(lazy_cands)
    for ec, lc in zip(eager_cands, lazy_cands, strict=True):
        assert lc.signals == ec.signals

    # Subsequent enrich calls reuse cached lazy vectors without calling the encoder again.
    count_after_first = len(lazy_encoded)
    again = [Candidate(e, list(owners[e])) for e in owners]
    lazy_scores.enrich(again)
    assert len(lazy_encoded) == count_after_first

    # Corrupting full.npy on a lazy snapshot is rejected.
    artifact = next((tmp_path / "lazy").glob("snapshots/*/full.npy"))
    artifact.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="context artifact"):
        prepare_context(catalog, 7, lazy_enc, tmp_path / "lazy", eager_views=False)


def test_prepare_context_delta_refresh_and_on_demand_retriever(
        tmp_path, contextual_model, source_owners):
    from ken.embedder.contextual_onnx import ContextEncoder, ContextModel
    from ken.model_assets import ModelAssets, ModelPreparationError
    from ken.retrieval.context_preparation import OnDemandContextualRetriever, prepare_context
    from ken.retrieval.model import Candidate
    from ken.retrieval.piece_catalog import SourceCatalog
    from ken.retrieval.profile import ContextualRetrieval
    from ken.retrieval.source_views import SOURCE_VIEW_PROJECTION

    root, owners, _keys = source_owners
    modelroot, record = contextual_model
    model = ContextModel(ModelAssets.from_dict(record), "find ", "test")
    view_model = replace(model, document_projection=SOURCE_VIEW_PROJECTION).spec
    policy = ContextualRetrieval(model.spec, view_model=view_model)
    catalog = SourceCatalog(root, owners)
    encoder = ContextEncoder(model, snapshot=modelroot)
    cache_dir = tmp_path / "delta-cache"

    # Without build and with max_build_missing=0, uncached owners raise ModelPreparationError.
    with pytest.raises(ModelPreparationError):
        prepare_context(catalog, 1, encoder, cache_dir, build=False, eager_views=False, max_build_missing=0)

    # With max_build_missing >= len(owners), delta refresh builds and publishes the snapshot.
    retriever = prepare_context(
        catalog, 1, encoder, cache_dir, build=False, eager_views=False, max_build_missing=len(owners)
    )
    assert len(retriever.vectors.owners) == len(owners)

    # OnDemandContextualRetriever produces the exact same enrichment signals as the full snapshot.
    on_demand = OnDemandContextualRetriever(encoder, catalog, cache_dir)
    full_scores = retriever.score("red", "find red", owners, generation=1, policy=policy)
    od_scores = on_demand.score("red", "find red", owners, generation=1, policy=policy)
    full_cands = [Candidate(e, list(owners[e])) for e in owners]
    od_cands = [Candidate(e, list(owners[e])) for e in owners]
    full_scores.enrich(full_cands)
    od_scores.enrich(od_cands)
    for fc, oc in zip(full_cands, od_cands, strict=True):
        assert oc.signals == fc.signals
