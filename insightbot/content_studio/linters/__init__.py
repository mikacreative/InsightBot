"""Deterministic tenant compliance linter registry."""

from __future__ import annotations

import datetime as dt
from typing import Callable

from .sunlife_linter import LintFinding, LintReport, lint_sunlife

LinterFn = Callable[..., LintReport]


def lint_noop(
    text: str,
    *,
    source_text: str = "",
    verified_kb_text: str = "",
    reference_date: dt.date | None = None,
) -> LintReport:
    """Default no-op linter for tenants without custom deterministic rules."""
    _ = (text, source_text, verified_kb_text, reference_date)
    return LintReport(
        verdict="GREEN",
        findings=(),
        summary={
            "red_count": 0,
            "yellow_count": 0,
            "total_count": 0,
            "rule_ids": [],
            "blocked": False,
        },
        elapsed_ms=0.0,
    )


_REGISTRY: dict[str, LinterFn] = {
    "sunlife": lint_sunlife,
    "sunlife_linter": lint_sunlife,
    "default": lint_noop,
}


def get_linter(name: str) -> LinterFn:
    key = (name or "default").strip().lower()
    return _REGISTRY.get(key, lint_noop)


__all__ = ["LintFinding", "LintReport", "LinterFn", "get_linter", "lint_noop", "lint_sunlife"]
