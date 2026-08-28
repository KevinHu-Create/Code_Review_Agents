"""State helpers for the review graph.

The graph keeps business data under stable namespaces and lets nodes return
small state patches. Nested dictionaries merge recursively; lists and scalar
values are replaced by the latest patch.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

REVIEW_STATE_NAMESPACES = (
    "input",
    "context",
    "plan",
    "artifacts",
    "execution",
    "report",
    "outputs",
)


def empty_review_state() -> dict[str, Any]:
    """Create the canonical namespace layout for one review run."""
    return {namespace: {} for namespace in REVIEW_STATE_NAMESPACES}


def merge_state(state: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Return a new state with a state patch merged into it."""
    merged = deepcopy(dict(state))
    for namespace in REVIEW_STATE_NAMESPACES:
        merged.setdefault(namespace, {})
    _merge_dict(merged, patch)
    for namespace in REVIEW_STATE_NAMESPACES:
        merged.setdefault(namespace, {})
    return merged


def exportable_state(state: Mapping[str, Any]) -> dict[str, Any]:
    """Return only canonical namespaces, suitable for JSON export."""
    return {namespace: deepcopy(state.get(namespace, {})) for namespace in REVIEW_STATE_NAMESPACES}


def _merge_dict(target: dict[str, Any], patch: Mapping[str, Any]) -> None:
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            _merge_dict(target[key], value)
        else:
            target[key] = deepcopy(value)
