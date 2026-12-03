"""Unified Adaptive Intelligence Briefing Engine (MVP).

Implements the 2026-12-02 architecture consensus:
- Pluggable data connectors emitting a unified Fact Protocol (TextFact + MetricFact)
- 3-layer lightweight memory (Semantic + Procedural Guidelines + Episodic Delta Slices)
- Dual-layer output (executive HTML email + self-contained read-only evidence web page)
- Email-reply light self-learning with sender policy and conflict-resolving reconciliation
"""

from .models import (
    BriefPackage,
    ConnectorStatus,
    EpisodicSlice,
    Finding,
    MetricFact,
    TextFact,
)

__all__ = [
    "BriefPackage",
    "ConnectorStatus",
    "EpisodicSlice",
    "Finding",
    "MetricFact",
    "TextFact",
]
