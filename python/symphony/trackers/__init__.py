"""Tracker adapter registry."""

from __future__ import annotations

from .base import ToolResult, TrackerAdapter, TrackerError
from .file import FileTrackerAdapter
from .github import GitHubAdapter
from .linear import LinearAdapter

ADAPTERS: dict[str, type[TrackerAdapter]] = {
    LinearAdapter.KIND: LinearAdapter,
    FileTrackerAdapter.KIND: FileTrackerAdapter,
    GitHubAdapter.KIND: GitHubAdapter,
}


def adapter_class(kind: str | None) -> type[TrackerAdapter] | None:
    if not isinstance(kind, str):
        return None
    return ADAPTERS.get(kind.strip().lower())


def build_adapter(config) -> TrackerAdapter:
    cls = adapter_class(config.kind)
    if cls is None:
        raise TrackerError("unsupported_tracker_kind", f"unsupported tracker.kind {config.kind!r}")
    return cls(config)


__all__ = [
    "ADAPTERS",
    "ToolResult",
    "TrackerAdapter",
    "TrackerError",
    "adapter_class",
    "build_adapter",
]
