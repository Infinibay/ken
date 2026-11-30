"""Snapshot-derived resources shared by a batch of independent queries."""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

from .model import FactIndex

if TYPE_CHECKING:
    from ken.kql2.source_execution import SourceView


def _ir_size_estimate(ir) -> int:
    return 512 + 1024 * len(ir.operations) + 1024 * len(ir.entities)


def _body_context_size_estimate(ctx) -> int:
    # The underlying IR is already accounted for in body_units; count the derived
    # per-context maps, local nodes, and caches conservatively in O(1).
    return 512 + 512 * len(ctx.operations) + 256 * len(ctx.local_nodes) + 256 * len(ctx.calls)


class ExecutionResources:
    """Share indexes, never bindings, evidence, match caches or budget state.

    Lifetime is explicit: the caller owns one resource set for one FactIndex.
    Lazy construction also avoids building BODY views for cached/graph-only rules.
    """

    def __init__(self, index: FactIndex):
        self.index = index

    @cached_property
    def source_view(self) -> SourceView:
        from ken.kql2.source_execution import SourceView

        factory = getattr(self.index, 'source_view', None)
        return factory() if factory is not None else SourceView(self.index)

    @cached_property
    def body_units(self):
        from ken.kql2.cache import ArtifactCache

        return ArtifactCache(8_000_000, sizer=_ir_size_estimate)

    @cached_property
    def body_contexts(self):
        from ken.kql2.cache import ArtifactCache

        return ArtifactCache(8_000_000, sizer=_body_context_size_estimate)

    @cached_property
    def property_postings(self):
        from ken.kql2.cache import ArtifactCache

        return ArtifactCache(4_000_000)
