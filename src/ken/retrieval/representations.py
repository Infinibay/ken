"""Build independent identity/behavior projections from the same source evidence."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any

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
    newline_compositional: bool = False,
    return_counts: bool = False,
):
    """Exact batched equivalent of ``[_prefix(t, b, counter) for t, b in zip(texts, budgets)]``.

    Runs fast token counts first and only invokes ``offset_provider`` on the
    (typically tiny) subset of strings that exceed their token budget.
    """
    n = len(texts)
    out = [""] * n
    out_counts = [0] * n
    active = [i for i in range(n) if budgets[i] > 0 and texts[i]]
    if not active:
        return (out, out_counts) if return_counts else out
    lows: dict[int, int] = {}
    highs: dict[int, int] = {}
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
    unique_counts = batch_counter(unique_texts)
    overflow: list[tuple[int, int]] = []
    for i, slot in zip(active, active_slots, strict=True):
        c = unique_counts[slot]
        if c <= budgets[i]:
            out[i] = texts[i]
            out_counts[i] = c
        else:
            overflow.append((i, slot))

    if overflow and offset_provider is not None:
        need_slots: list[int] = []
        slot_to_off: dict[int, int] = {}
        for _, slot in overflow:
            if slot not in slot_to_off:
                slot_to_off[slot] = len(need_slots)
                need_slots.append(slot)
        off_list = offset_provider([unique_texts[s] for s in need_slots])
        candidates: list[tuple[int, int]] = []
        for i, slot in overflow:
            offsets = off_list[slot_to_off[slot]]
            budget = budgets[i]
            if len(offsets) <= budget:
                out[i] = texts[i]
                out_counts[i] = len(offsets)
                continue
            cut = int(offsets[budget][0])
            if cut < int(offsets[budget - 1][1]):
                cut = int(offsets[budget - 1][1])
            text = texts[i]
            # For whitespace-splitting pre-tokenizers (BertPreTokenizer + WordPiece),
            # a cut at a whitespace boundary cannot split a word, so text[:cut] has
            # exact token count `budget` without a verification pass.
            if newline_compositional and (
                cut == len(text)
                or text[cut].isspace()
                or (cut > 0 and text[cut - 1].isspace())
            ):
                out[i] = text[:cut]
                out_counts[i] = budget
            else:
                candidates.append((i, cut))
        if candidates:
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
                    out_counts[i] = c_at
                elif c_at <= budgets[i]:
                    lows[i] = cut
                    highs[i] = len(texts[i])
                else:
                    lows[i] = 0
                    highs[i] = max(0, cut - 1)
    elif overflow:
        for i, _ in overflow:
            lows[i] = 0
            highs[i] = len(texts[i])

    recount_needed: list[int] = []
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
                if lows[i] == mid and count <= budgets[i]:
                    out_counts[i] = count
                else:
                    recount_needed.append(i)
                del lows[i]
                del highs[i]
    if return_counts and recount_needed:
        final_counts = batch_counter([out[i] for i in recount_needed])
        for i, c in zip(recount_needed, final_counts, strict=True):
            out_counts[i] = c
    return (out, out_counts) if return_counts else out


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
    compositional = bool(getattr(encoder, "is_newline_compositional", False))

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
            headers,
            [limit] * len(headers),
            batch_counter,
            offset_provider=offset_provider,
            newline_compositional=compositional,
        )

    if view != "behavior":
        raise ValueError("unknown retrieval view")

    n = len(passages)
    body_limit = min(profile.max_tokens, available - 24)
    if compositional:
        # By `compositional_token_length_additive` and `bounded_behavior_budget_sound`
        # (docs/proofs/EmbedReductions.lean), token counts add strictly across `\n`
        # separators, so no post-concatenation re-tokenization passes are needed.
        sep_src_len, sep_doc_len = batch_counter(["\nSource:\n", "\nDocumentation:\n"])
        bodies, body_counts = _prefix_batch(
            [p.fields["body"] for p in passages],
            [body_limit] * n,
            batch_counter,
            offset_provider=offset_provider,
            newline_compositional=True,
            return_counts=True,
        )
        header_budgets = [min(128, available - (sep_src_len + bc)) for bc in body_counts]
        bounded_headers, header_counts = _prefix_batch(
            headers,
            header_budgets,
            batch_counter,
            offset_provider=offset_provider,
            newline_compositional=True,
            return_counts=True,
        )
        texts = [
            header + "\nSource:\n" + body
            for header, body in zip(bounded_headers, bodies, strict=True)
        ]
        docs = [p.fields["documentation"] for p in passages]
        doc_indices = [i for i, doc in enumerate(docs) if doc]
        if doc_indices:
            doc_budgets = [
                min(64, available - (header_counts[i] + sep_src_len + body_counts[i] + sep_doc_len))
                for i in doc_indices
            ]
            bounded_docs = _prefix_batch(
                [docs[i] for i in doc_indices],
                doc_budgets,
                batch_counter,
                offset_provider=offset_provider,
                newline_compositional=True,
            )
            for i, doc in zip(doc_indices, bounded_docs, strict=True):
                if doc:
                    texts[i] += "\nDocumentation:\n" + doc
        return texts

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


def _registered_compositional_static(encoder: Any) -> Any | None:
    """Return the underlying ``RegisteredStaticEncoder`` if eligible for linear composition."""
    reg = getattr(encoder, "registered", encoder)
    if (
        getattr(reg, "is_newline_compositional", False)
        and getattr(reg, "_emb_f32", None) is not None
        and callable(getattr(reg, "encode_fast_encodings", None))
        and callable(getattr(reg, "pool_encodings_unnormalized", None))
    ):
        return reg
    return None


def _bounded_and_composed_static_views(
    passages: Sequence[Passage],
    profile: RetrievalProfile,
    reg: Any,
) -> dict[str, tuple[list[str], list[np.ndarray]]]:
    """Single-pass tokenization + additive composition for BOTH identity & behavior views.

    Verified in ``docs/proofs/EmbedReductions.lean`` (``whitespace_pretok_append``,
    ``behavior_sum_homomorphism``, ``zero_row_annihilation``, ``l2_direction_scale_invariant``):
    tokenizing unique ``(headers, bodies, docs)`` once and summing their unnormalized
    float32 vectors yields identical bounded texts and L2-normalized vectors without
    re-tokenizing or re-pooling concatenated passage strings.
    """
    n = len(passages)
    avail_id = profile.identity.sequence_length - 6
    avail_beh = profile.behavior.sequence_length - 6
    if avail_id < 32 or avail_beh < 32:
        raise ValueError("encoder sequence budget is too small for code evidence")

    headers = [
        "\n".join((p.fields["identity"], p.fields["path"], p.fields["signature"]))
        for p in passages
    ]
    bodies = [p.fields["body"] for p in passages]
    docs = [p.fields["documentation"] for p in passages]

    # Collect unique nonempty field strings once across the entire corpus.
    uniq_list: list[str] = ["\nSource:\n", "\nDocumentation:\n"]
    uniq_idx: dict[str, int] = {"\nSource:\n": 0, "\nDocumentation:\n": 1}

    def _intern(s: str) -> int:
        if not s:
            return -1
        idx = uniq_idx.get(s)
        if idx is None:
            idx = len(uniq_list)
            uniq_idx[s] = idx
            uniq_list.append(s)
        return idx

    h_slots = [_intern(s) for s in headers]
    b_slots = [_intern(s) for s in bodies]
    d_slots = [_intern(s) for s in docs]

    # ONE single Rust tokenization call for all unique field strings!
    uniq_encs = reg.encode_fast_encodings(uniq_list)
    uniq_lens = [len(e) for e in uniq_encs]
    sep_src_len = uniq_lens[0]
    sep_doc_len = uniq_lens[1]

    # Helper: resolve bounded strings (and lengths) using precomputed lengths,
    # computing offsets ONLY on unique overflowing slots (skipping redundant re-counting).
    encode_offsets = reg.model.tokenizer.encode_batch

    # Cache offset encodings per unique slot so a slot overflowing in multiple views
    # (e.g. header in both identity & behavior) is offset-encoded only once.
    slot_offset_cache: dict[int, Any] = {}
    extra_texts: list[str] = []
    extra_encs: list[Any] = []
    extra_map: dict[str, int] = {}
    base_count = len(uniq_list)

    def _intern_extra(text: str, enc: Any | None = None) -> int:
        if not text:
            return -1
        existing = uniq_idx.get(text)
        if existing is not None:
            return existing
        pos = extra_map.get(text)
        if pos is not None:
            return pos
        pos = base_count + len(extra_texts)
        extra_map[text] = pos
        extra_texts.append(text)
        extra_encs.append(enc)
        return pos

    class _SliceEncoding:
        """Lightweight view over a prefix of token IDs for direct pooling without re-tokenizing."""

        __slots__ = ("ids",)

        def __init__(self, ids: list[int]) -> None:
            self.ids = ids

        def __len__(self) -> int:
            return len(self.ids)

    def _resolve_field(
        raw_texts: list[str],
        slots: list[int],
        budgets: list[int],
    ) -> tuple[list[str], list[int], list[int]]:
        """Return ``(bounded_texts, bounded_lens, pool_slots)``."""
        out_t = [""] * n
        out_l = [0] * n
        out_s = [-1] * n
        overflow_idx: list[int] = []
        need_off_slots: list[int] = []
        need_off_seen: set[int] = set()
        for i in range(n):
            slot = slots[i]
            b = budgets[i]
            if slot < 0 or b <= 0:
                continue
            length = uniq_lens[slot]
            if length <= b:
                out_t[i] = raw_texts[i]
                out_l[i] = length
                out_s[i] = slot
            else:
                overflow_idx.append(i)
                if slot not in slot_offset_cache and slot not in need_off_seen:
                    need_off_seen.add(slot)
                    need_off_slots.append(slot)
        if need_off_slots:
            off_encs = encode_offsets([uniq_list[s] for s in need_off_slots], add_special_tokens=False)
            for s, oenc in zip(need_off_slots, off_encs, strict=True):
                slot_offset_cache[s] = oenc
        if overflow_idx:
            # Resolve unique (slot, budget) pairs once!
            pair_result: dict[tuple[int, int], tuple[str, int, int]] = {}
            candidates: list[tuple[tuple[int, int], str, int]] = []
            for i in overflow_idx:
                key = (slots[i], budgets[i])
                if key in pair_result:
                    continue
                pair_result[key] = ("", 0, -1)  # placeholder
                oenc = slot_offset_cache[key[0]]
                offsets = oenc.offsets
                b = key[1]
                text = uniq_list[key[0]]
                cut = int(offsets[b][0])
                if cut < int(offsets[b - 1][1]):
                    cut = int(offsets[b - 1][1])
                if cut == len(text) or text[cut].isspace() or (cut > 0 and text[cut - 1].isspace()):
                    sliced = text[:cut]
                    pslot = _intern_extra(sliced, _SliceEncoding(oenc.ids[:b]))
                    pair_result[key] = (sliced, b, pslot)
                else:
                    candidates.append((key, text, cut))
            if candidates:
                check_texts: list[str] = []
                meta: list[tuple[tuple[int, int], str, int, bool]] = []
                for key, text, cut in candidates:
                    check_texts.append(text[:cut])
                    has_next = cut < len(text)
                    if has_next:
                        check_texts.append(text[:cut + 1])
                    meta.append((key, text, cut, has_next))
                check_encs = reg.encode_fast_encodings(check_texts)
                lows: dict[tuple[int, int], int] = {}
                highs: dict[tuple[int, int], int] = {}
                key_text: dict[tuple[int, int], str] = {}
                pos = 0
                for key, text, cut, has_next in meta:
                    enc_at = check_encs[pos]
                    c_at = len(enc_at)
                    pos += 1
                    if has_next:
                        c_next = len(check_encs[pos])
                        pos += 1
                    else:
                        c_next = key[1] + 1
                    if c_at <= key[1] and c_next > key[1]:
                        sliced = text[:cut]
                        pslot = _intern_extra(sliced, enc_at)
                        pair_result[key] = (sliced, c_at, pslot)
                    elif c_at <= key[1]:
                        lows[key] = cut
                        highs[key] = len(text)
                        key_text[key] = text
                    else:
                        lows[key] = 0
                        highs[key] = max(0, cut - 1)
                        key_text[key] = text
                while lows:
                    keys = list(lows)
                    mids = [(lows[k] + highs[k] + 1) // 2 for k in keys]
                    mid_encs = reg.encode_fast_encodings(
                        [key_text[k][:m] for k, m in zip(keys, mids, strict=True)]
                    )
                    for k, mid, menc in zip(keys, mids, mid_encs, strict=True):
                        c = len(menc)
                        if c <= k[1]:
                            lows[k] = mid
                        else:
                            highs[k] = mid - 1
                        if lows[k] >= highs[k]:
                            sliced = key_text[k][: lows[k]]
                            if lows[k] == mid and c <= k[1]:
                                pslot = _intern_extra(sliced, menc)
                                pair_result[k] = (sliced, c, pslot)
                            else:
                                pslot = _intern_extra(sliced, None)
                                pair_result[k] = (sliced, -1, pslot)
                            del lows[k]
                            del highs[k]
                # Tokenize any rare binary-search keys that landed on `lows[k] != mid`.
                need_fill = [idx for idx, enc in enumerate(extra_encs) if enc is None]
                if need_fill:
                    filled = reg.encode_fast_encodings([extra_texts[idx] for idx in need_fill])
                    for idx, enc in zip(need_fill, filled, strict=True):
                        extra_encs[idx] = enc
                    for k, (sliced, clen, pslot) in list(pair_result.items()):
                        if clen == -1:
                            if pslot >= base_count:
                                pair_result[k] = (sliced, len(extra_encs[pslot - base_count]), pslot)
                            elif pslot >= 0:
                                pair_result[k] = (sliced, uniq_lens[pslot], pslot)
                            else:
                                pair_result[k] = (sliced, 0, pslot)
            for i in overflow_idx:
                t, l, ps = pair_result[(slots[i], budgets[i])]
                out_t[i] = t
                out_l[i] = l
                out_s[i] = ps
        return out_t, out_l, out_s

    id_limit = min(avail_id, 192)
    id_texts, _, id_slots = _resolve_field(headers, h_slots, [id_limit] * n)

    body_limit = min(profile.max_tokens, avail_beh - 24)
    b_texts, b_lens, b_pool_slots = _resolve_field(bodies, b_slots, [body_limit] * n)

    beh_h_budgets = [min(128, avail_beh - (sep_src_len + bl)) for bl in b_lens]
    beh_h_texts, beh_h_lens, beh_h_slots = _resolve_field(headers, h_slots, beh_h_budgets)

    doc_budgets = [
        min(64, avail_beh - (beh_h_lens[i] + sep_src_len + b_lens[i] + sep_doc_len))
        if d_slots[i] >= 0
        else 0
        for i in range(n)
    ]
    d_texts, _, d_pool_slots = _resolve_field(docs, d_slots, doc_budgets)

    all_encs = uniq_encs + extra_encs
    # Only pool the slots actually referenced by bounded fields (avoids pooling full
    # untrimmed versions of overflowed strings that are never used as-is!).
    needed_slots: set[int] = {0, 1}
    for arr in (id_slots, b_pool_slots, beh_h_slots, d_pool_slots):
        for s in arr:
            if s >= 0:
                needed_slots.add(s)
    ordered_slots = sorted(needed_slots)
    slot_to_compact = {s: idx for idx, s in enumerate(ordered_slots)}
    compact_sums = reg.pool_encodings_unnormalized(
        [all_encs[s] for s in ordered_slots],
        max_length=None,
    )
    dim = compact_sums.shape[1]
    # Append one zero row at the end for empty fields (index = len(ordered_slots)).
    zero_row = len(ordered_slots)
    table = np.vstack([compact_sums, np.zeros((1, dim), dtype=np.float32)])

    def _remap(slots_arr: list[int]) -> np.ndarray:
        return np.fromiter(
            (slot_to_compact[s] if s >= 0 else zero_row for s in slots_arr),
            dtype=np.intp,
            count=n,
        )

    src_sep_vec = table[slot_to_compact[0]]
    doc_sep_vec = table[slot_to_compact[1]]

    # Identity view: normalize unique header sums only!
    id_compact = _remap(id_slots)
    id_norm_table = table.copy()
    reg.normalize_sums(id_norm_table)
    id_vecs = [id_norm_table[idx] for idx in id_compact]

    # Behavior view: linear additive composition S(h) + S_src + S(b) [+ S_doc_sep + S(d)]!
    beh_h_idx = _remap(beh_h_slots)
    b_idx = _remap(b_pool_slots)
    d_idx = _remap(d_pool_slots)
    beh_sums = table[beh_h_idx] + table[b_idx]
    beh_sums += src_sep_vec
    has_doc_mask = d_idx != zero_row
    if np.any(has_doc_mask):
        beh_sums[has_doc_mask] += doc_sep_vec + table[d_idx[has_doc_mask]]
    reg.normalize_sums(beh_sums)
    beh_texts = [
        (
            f"{h}\nSource:\n{b}\nDocumentation:\n{d}"
            if d
            else f"{h}\nSource:\n{b}"
        )
        for h, b, d in zip(beh_h_texts, b_texts, d_texts, strict=True)
    ]
    beh_vecs = [beh_sums[i] for i in range(n)]
    return {
        "identity": (id_texts, id_vecs),
        "behavior": (beh_texts, beh_vecs),
    }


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
    pids = list(passages)
    passage_list = list(passages.values())
    id_enc = encoders["identity"] if encoders else load_encoder(profile.identity)
    beh_enc = encoders["behavior"] if encoders else load_encoder(profile.behavior)
    reg_id = _registered_compositional_static(id_enc)
    reg_beh = _registered_compositional_static(beh_enc)
    prepared: dict[str, tuple[dict[int, str], dict[int, np.ndarray]]] = {}

    if (
        reg_id is not None
        and reg_id is reg_beh
        and profile.identity.sequence_length <= 512
        and profile.behavior.sequence_length <= 512
    ):
        composed = _bounded_and_composed_static_views(passage_list, profile, reg_id)
        for view in ("identity", "behavior"):
            bounded, vecs = composed[view]
            all_texts = dict(zip(pids, bounded, strict=True))
            pending = pending_texts(conn, view, profile.vector_revision(view), all_texts)
            if not pending:
                continue
            by_pid = dict(zip(pids, vecs, strict=True))
            prepared[view] = (pending, {pid: by_pid[pid] for pid in pending})
    else:
        for view, encoder in (("identity", id_enc), ("behavior", beh_enc)):
            bounded = bounded_passage_texts(passage_list, view, profile, encoder)
            texts = dict(zip(pids, bounded, strict=True))
            texts = pending_texts(conn, view, profile.vector_revision(view), texts)
            if not texts:
                continue
            by_text = encode_texts(conn, view, profile.vector_revision(view), list(texts.values()), encoder)
            prepared[view] = (texts, {pid: by_text[text] for pid, text in texts.items()})
    empty_vectors = (
        len(passages) >= 2000
        and conn.execute("SELECT 1 FROM ci_passage_vectors LIMIT 1").fetchone() is None
    )
    empty_embeddings = (
        empty_vectors
        and conn.execute("SELECT 1 FROM ci_retrieval_embeddings LIMIT 1").fetchone() is None
    )
    disabled_fks_for_bulk = False
    tuned_pragmas = False
    if empty_vectors and prepared and not conn.in_transaction:
        try:
            conn.execute("PRAGMA cache_size = -131072")
            conn.execute("PRAGMA temp_store = MEMORY")
            tuned_pragmas = True
            fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
            if fk_row and int(fk_row[0]) == 1:
                conn.execute("PRAGMA foreign_keys = OFF")
                disabled_fks_for_bulk = True
        except sqlite3.OperationalError:
            pass
    try:
        with immediate(conn):
            if generation(conn) != source_generation:
                raise IndexVersionError("source changed while encoding; retry indexing")
            deferred_pv_index = False
            deferred_dim_index = False
            if empty_vectors and prepared:
                try:
                    conn.execute("DROP INDEX IF EXISTS idx_ci_passage_vectors_embedding")
                    deferred_pv_index = True
                    if empty_embeddings:
                        conn.execute("DROP INDEX IF EXISTS idx_ci_retrieval_embeddings_dim")
                        deferred_dim_index = True
                except sqlite3.OperationalError:
                    pass
            try:
                for view, (texts, vectors_by_id) in prepared.items():
                    put_embeddings(conn, view, profile.vector_revision(view), texts, vectors_by_id)
            finally:
                if deferred_dim_index:
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_ci_retrieval_embeddings_dim "
                        "ON ci_retrieval_embeddings(view,model_revision,dimension)"
                    )
                if deferred_pv_index:
                    conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_ci_passage_vectors_embedding "
                        "ON ci_passage_vectors(embedding_id)"
                    )
            conn.execute("INSERT INTO meta(key,value) VALUES ('retrieval_profile',?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (json.dumps(profile.to_dict(), sort_keys=True),))
            if prepared and not empty_vectors:
                reclaim_embeddings(conn)
            conn.execute("INSERT INTO meta(key,value) VALUES ('retrieval_representation_version',?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(profile.representation_version),))
            conn.execute("INSERT INTO meta(key,value) VALUES ('retrieval_profile_fingerprint',?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (profile.fingerprint,))
    finally:
        if disabled_fks_for_bulk:
            conn.execute("PRAGMA foreign_keys = ON")
        if tuned_pragmas:
            try:
                conn.execute("PRAGMA cache_size = -16384")
            except sqlite3.OperationalError:
                pass
