"""[bbl-patch] Feature operations shared by MCP tool handlers and batch callers.

Each module here holds the behavior of one feature tool (validation, smart
defaults, payload building, apply) as plain functions, so the MCP dispatch in
`server.py` and other callers (such as a feature-list compiler) run the same
code path. Tool handlers only translate arguments in and JSON out.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

from ..api.feature_apply import FeatureApplyResult


@dataclass
class OpResult:
    """Outcome of applying one feature operation."""

    result: FeatureApplyResult
    notes: List[str] = field(default_factory=list)
