"""Build independent identity/behavior projections from the same source evidence."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence

import numpy as np

from ken.retrieval.embedding_store import (IndexVersionError, cached_embeddings, pending_texts,
                                           put_embeddings, reclaim_embeddings, retrieval_snapshot)
from ken.retrieval.model import Passage
from ken.retrieval.profile import Encoder, RetrievalProfile, load_encoder
from ken.retrieval.storage import generation, load_passage_map
from ken.retrieval.passages import lexical_token_count
from ken.vectors import immediate


def passage_text(passage: Passage, view: str) -> str:
    fields = passage.fields
    if view == "identity":
        return "\n".join((fields["identity"], fields["signature"][:600], fields["path"]))
    if view == "behavior":
        return "\n".join((fields["path"], fields["identity"], fields["body"],
                          "Documentation: " + fields["documentation"][:600]))
    raise ValueError("unknown retrieval view")


def _prefix(text: str, budget: int, counter, *, offset_provider=None) -> str:
    if budget <= 0 or not text:
        return ""
    if offset_provider is not None:
        offsets = offset_provider([text])[0]
        if len(offsets) <= budget:
            return text
        cut = int(offsets[budget][0])
        if cut < int(offsets[budget - 1][1]):
            cut = int(offsets[budget - 1][1])
        c_at = counter(text[:cut])
        c_next = counter(text[:cut + 1]) if cut < len(text) else budget + 1
        if c_at <= budget and c_next > budget:
            return text[:cut]
        low, high = (cut, len(text)) if c_at <= budget else (0, max(0, cut - 1))
    else:
        if counter(text) <= budget:
            return text
        low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if counter(text[:middle]) <= budget:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def bounded_passage_text(passage: Passage, view: str, profile: RetrievalProfile, encoder) -> str:
    fields = passage.fields
    counter = getattr(encoder, "token_count", lexical_token_count)
    offset_provider = getattr(encoder, "token_offsets", None)
    # Reserve special tokens and the longest passage prefix in the supported encoders.
    available = getattr(profile, view).sequence_length - 6
    if available < 32:
        raise ValueError("encoder sequence budget is too small for code evidence")
    header = "\n".join((fields["identity"], fields["path"], fields["signature"]))
    if view == "identity":
        return _prefix(header, min(available, 192), counter, offset_provider=offset_provider)
    if view != "behavior":
        raise ValueError("unknown retrieval view")
    body = _prefix(fields["body"], min(profile.max_tokens, available - 24), counter, offset_provider=offset_provider)
    header = _prefix(header, min(128, available - counter("\nSource:\n" + body)), counter, offset_provider=offset_provider)
    text = header + "\nSource:\n" + body
    while counter(text) > available and header:
        header = header[:-1]
        text = header + "\nSource:\n" + body
    documentation_field = fields["documentation"]
    if documentation_field:
        remaining = available - counter(text + "\nDocumentation:\n")
        documentation = _prefix(documentation_field, min(64, remaining), counter, offset_provider=offset_provider)
        if documentation:
            text += "\nDocumentation:\n" + documentation
    if counter(text) > available:
        raise ValueError("projection exceeds its actual tokenizer budget")
    return text


def _prefix_batch(
    texts: list[str],
    budgets: list[int],
    batch_counter,
    *,
    offset_provider=None,
) -> list[str]:
    """Exact batched equivalent of ``[_prefix(t, b, counter) for t, b in zip(texts, budgets)]``."""
    n = len(texts)
    out = [""] * n
    active = [i for i in range(n) if budgets[i] > 0 and texts[i]]
    if not active:
        return out
    lows: dict[int, int] = {}
    highs: dict[int, int] = {}
    if offset_provider is not None:
        # One-pass fast path: use token character offsets to jump directly to the
        # exact prefix cutoff instead of running ~12 character binary-search rounds.
        unique_texts: list[str] = []
        seen: dict[str, int] = {}
        active_slots: list[int] = []
        for i in active:
            text = texts[i]
            slot = seen.get(text)
            if slot is None:
                slot = len(unique_texts)
                seen[text] = slot
                unique_texts.append(text)
            active_slots.append(slot)
        unique_offsets = offset_provider(unique_texts)
        candidates: list[tuple[int, int]] = []
        for i, slot in zip(active, active_slots, strict=True):
            offsets = unique_offsets[slot]
            budget = budgets[i]
            if len(offsets) <= budget:
                out[i] = texts[i]
            else:
                # Start of token `budget` (0-indexed) includes any trailing whitespace
                # after token `budget - 1` that does not form a new token.
                cut = int(offsets[budget][0])
                if cut < int(offsets[budget - 1][1]):
                    cut = int(offsets[budget - 1][1])
                candidates.append((i, cut))
        if candidates:
            # Verify candidate cuts in a single batched tokenization pass:
            # exact match iff count(text[:cut]) <= budget and count(text[:cut+1]) > budget.
            check_texts: list[str] = []
            check_meta: list[tuple[int, int, bool]] = []
            for i, cut in candidates:
                text = texts[i]
                check_texts.append(text[:cut])
                has_next = cut < len(text)
                if has_next:
                    check_texts.append(text[:cut + 1])
                check_meta.append((i, cut, has_next))
            check_counts = batch_counter(check_texts)
            pos = 0
            for i, cut, has_next in check_meta:
                c_at = check_counts[pos]
                pos += 1
                if has_next:
                    c_next = check_counts[pos]
                    pos += 1
                else:
                    c_next = budgets[i] + 1
                if c_at <= budgets[i] and c_next > budgets[i]:
                    out[i] = texts[i][:cut]
                elif c_at <= budgets[i]:
                    lows[i] = cut
                    highs[i] = len(texts[i])
                else:
                    lows[i] = 0
                    highs[i] = max(0, cut - 1)
    else:
        initial_counts = batch_counter([texts[i] for i in active])
        for i, count in zip(active, initial_counts, strict=True):
            if count <= budgets[i]:
                out[i] = texts[i]
            else:
                lows[i] = 0
                highs[i] = len(texts[i])
    while lows:
        indices = list(lows)
        mids = [(lows[i] + highs[i] + 1) // 2 for i in indices]
        counts = batch_counter([texts[i][:m] for i, m in zip(indices, mids, strict=True)])
        for i, mid, count in zip(indices, mids, counts, strict=True):
            if count <= budgets[i]:
                lows[i] = mid
            else:
                highs[i] = mid - 1
            if lows[i] >= highs[i]:
                out[i] = texts[i][: lows[i]]
                del lows[i]
                del highs[i]
    return out


def _dedup_batch_counter(batch_counter):
    """Deduplicate identical strings before batch tokenization while preserving order."""
    def count(texts: list[str]) -> list[int]:
        if len(texts) <= 1:
            return batch_counter(texts)
        unique: list[str] = []
        seen: dict[str, int] = {}
        slots: list[int] = []
        for text in texts:
            idx = seen.get(text)
            if idx is None:
                idx = len(unique)
                seen[text] = idx
                unique.append(text)
            slots.append(idx)
        if len(unique) == len(texts):
            return batch_counter(texts)
        unique_counts = batch_counter(unique)
        return [unique_counts[slot] for slot in slots]
    return count


def bounded_passage_texts(
    passages: Sequence[Passage],
    view: str,
    profile: RetrievalProfile,
    encoder,
) -> list[str]:
    """Batch version of :func:`bounded_passage_text` with identical output.

    Encoders that expose ``token_counts(texts)`` (e.g. HuggingFace
    ``encode_batch``) execute both budget checks and prefix binary searches in
    batches instead of per-passage scalar FFI calls.
    """
    if not passages:
        return []
    raw_batch_counter = getattr(encoder, "token_counts", None)
    if raw_batch_counter is None:
        return [bounded_passage_text(p, view, profile, encoder) for p in passages]
    batch_counter = _dedup_batch_counter(raw_batch_counter)
    offset_provider = getattr(encoder, "token_offsets", None)

    available = getattr(profile, view).sequence_length - 6
    if available < 32:
        raise ValueError("encoder sequence budget is too small for code evidence")

    headers = [
        "\n".join((p.fields["identity"], p.fields["path"], p.fields["signature"]))
        for p in passages
    ]
    if view == "identity":
        limit = min(available, 192)
        return _prefix_batch(
            headers, [limit] * len(headers), batch_counter, offset_provider=offset_provider
        )

    if view != "behavior":
        raise ValueError("unknown retrieval view")

    n = len(passages)
    body_limit = min(profile.max_tokens, available - 24)
    bodies = _prefix_batch(
        [p.fields["body"] for p in passages],
        [body_limit] * n,
        batch_counter,
        offset_provider=offset_provider,
    )
    source_bodies = ["\nSource:\n" + body for body in bodies]
    source_body_counts = batch_counter(source_bodies)
    header_budgets = [min(128, available - count) for count in source_body_counts]
    bounded_headers = _prefix_batch(
        headers, header_budgets, batch_counter, offset_provider=offset_provider
    )
    texts = [
        header + src_body
        for header, src_body in zip(bounded_headers, source_bodies, strict=True)
    ]

    # Guard against boundary token merges pushing header + "\nSource:\n" + body over budget.
    text_counts = batch_counter(texts)
    if any(count > available and not bounded_headers[i] for i, count in enumerate(text_counts)):
        raise ValueError("projection exceeds its actual tokenizer budget")
    over = [i for i, count in enumerate(text_counts) if count > available and bounded_headers[i]]
    recheck: set[int] = set(over)
    while over:
        for i in over:
            bounded_headers[i] = bounded_headers[i][:-1]
            texts[i] = bounded_headers[i] + source_bodies[i]
        counts = batch_counter([texts[i] for i in over])
        over = [
            i
            for i, count in zip(over, counts, strict=True)
            if count > available and bounded_headers[i]
        ]

    docs = [p.fields["documentation"] for p in passages]
    doc_indices = [i for i, doc in enumerate(docs) if doc]
    if doc_indices:
        sep_counts = batch_counter([texts[i] + "\nDocumentation:\n" for i in doc_indices])
        doc_budgets = [min(64, available - count) for count in sep_counts]
        bounded_docs = _prefix_batch(
            [docs[i] for i in doc_indices],
            doc_budgets,
            batch_counter,
            offset_provider=offset_provider,
        )
        for i, doc in zip(doc_indices, bounded_docs, strict=True):
            if doc:
                texts[i] += "\nDocumentation:\n" + doc
                recheck.add(i)

    if recheck:
        final_counts = batch_counter([texts[i] for i in sorted(recheck)])
        if any(count > available for count in final_counts):
            raise ValueError("projection exceeds its actual tokenizer budget")
    return texts


def encode_texts(conn: sqlite3.Connection, view: str, revision: str,
                 texts: list[str], encoder: Encoder) -> dict[str, np.ndarray]:
    """Reuse content-addressed artifacts and encode each missing text once."""
    unique = list(dict.fromkeys(texts))
    by_text = cached_embeddings(conn, view, revision, unique)
    missing = [text for text in unique if text not in by_text]
    vectors = encoder.embed_passages(missing) if missing else []
    if len(vectors) != len(missing):
        raise ValueError("encoder returned a different number of embeddings")
    by_text.update(zip(missing, vectors, strict=True))
    return by_text


def index_embeddings(conn: sqlite3.Connection, profile: RetrievalProfile, *,
                     encoders: Mapping[str, Encoder] | None = None) -> None:
    with retrieval_snapshot(conn) as snapshot:
        passages = load_passage_map(conn)
        source_generation = snapshot.generation
    if not passages:
        raise ValueError("no source passages indexed; run source indexing first")
    prepared = {}
    for view in ("identity", "behavior"):
        spec = getattr(profile, view)
        encoder = encoders[view] if encoders else load_encoder(spec)
        pids = list(passages)
        bounded = bounded_passage_texts(list(passages.values()), view, profile, encoder)
        texts = dict(zip(pids, bounded, strict=True))
        texts = pending_texts(conn, view, profile.vector_revision(view), texts)
        if not texts:
            continue
        by_text = encode_texts(conn, view, profile.vector_revision(view), list(texts.values()), encoder)
        prepared[view] = (texts, {pid: by_text[text] for pid, text in texts.items()})
    with immediate(conn):
        if generation(conn) != source_generation:
            raise IndexVersionError("source changed while encoding; retry indexing")
        for view, (texts, vectors_by_id) in prepared.items():
            put_embeddings(conn, view, profile.vector_revision(view), texts, vectors_by_id)
        conn.execute("INSERT INTO meta(key,value) VALUES ('retrieval_profile',?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (json.dumps(profile.to_dict(), sort_keys=True),))
        if prepared:
            reclaim_embeddings(conn)
        conn.execute("INSERT INTO meta(key,value) VALUES ('retrieval_representation_version',?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(profile.representation_version),))
        conn.execute("INSERT INTO meta(key,value) VALUES ('retrieval_profile_fingerprint',?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (profile.fingerprint,))
