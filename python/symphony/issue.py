"""Normalized issue model (SPEC section 4.1.1) and normalization helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def normalize_state(value: Any) -> str:
    """Trim + lowercase for scheduler comparisons (SPEC 4.2)."""
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def normalize_labels(values: Any) -> list[str]:
    """Trimmed, lowercased, de-duplicated, non-blank labels (SPEC 11.3)."""
    out: list[str] = []
    if not isinstance(values, (list, tuple)):
        return out
    for value in values:
        if not isinstance(value, str):
            continue
        label = value.strip().lower()
        if label and label not in out:
            out.append(label)
    return out


def parse_rfc3339(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None  # RFC 3339 requires an offset
    return parsed


def present_string(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != ""


def parse_priority(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip())
    return None


@dataclass(frozen=True)
class BlockerRef:
    id: str | None = None
    identifier: str | None = None
    state: str | None = None
    title: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out = {"id": self.id, "identifier": self.identifier, "state": self.state}
        if self.title is not None:
            out["title"] = self.title
        return out


@dataclass(frozen=True)
class Issue:
    id: str
    identifier: str
    title: str
    state: str
    dispatchable: bool
    description: str | None = None
    priority: int | None = None
    branch_name: str | None = None
    url: str | None = None
    assignee_id: str | None = None
    labels: list[str] = field(default_factory=list)
    blocked_by: list[BlockerRef] = field(default_factory=list)
    sub_issues: list[BlockerRef] = field(default_factory=list)  # children (state = their tracker state)
    parent_identifier: str | None = None
    native_ref: dict[str, Any] | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def has_required_fields(self) -> bool:
        return all(present_string(v) for v in (self.id, self.identifier, self.title, self.state))

    def to_dict(self) -> dict[str, Any]:
        """All normalized fields with string keys, JSON/template safe (SPEC 12.2)."""
        return {
            "id": self.id,
            "native_ref": self.native_ref,
            "identifier": self.identifier,
            "title": self.title,
            "description": self.description,
            "priority": self.priority,
            "state": self.state,
            "branch_name": self.branch_name,
            "url": self.url,
            "assignee_id": self.assignee_id,
            "labels": list(self.labels),
            "blocked_by": [b.to_dict() for b in self.blocked_by],
            "sub_issues": [b.to_dict() for b in self.sub_issues],
            "parent_identifier": self.parent_identifier,
            "dispatchable": self.dispatchable,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
