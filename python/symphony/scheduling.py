"""Pure scheduling helpers: eligibility, sort order and backoff (SPEC 8.2-8.4)."""

from __future__ import annotations

from datetime import datetime, timezone

from .config import ServiceConfig
from .issue import Issue

CONTINUATION_DELAY_MS = 1_000
BASE_FAILURE_DELAY_MS = 10_000
_FAR_FUTURE = datetime.max.replace(tzinfo=timezone.utc)


def labels_match(issue: Issue, required: tuple[str, ...]) -> bool:
    labels = {label.strip().lower() for label in issue.labels}
    for label in required:
        wanted = label.strip().lower() if isinstance(label, str) else ""
        if not wanted or wanted not in labels:  # a blank configured label matches no issue
            return False
    return True


def issue_routable(issue: Issue, config: ServiceConfig) -> bool:
    """Adapter dispatchability + required labels only (state/claims/slots are checked elsewhere)."""
    return issue.dispatchable is True and labels_match(issue, config.tracker.required_labels)


def state_eligible(issue: Issue, config: ServiceConfig) -> bool:
    return config.tracker.is_active(issue.state) and not config.tracker.is_terminal(issue.state)


def sort_key(issue: Issue):
    priority_bucket = (0, issue.priority) if isinstance(issue.priority, int) and 1 <= issue.priority <= 4 else (1, 0)
    created = issue.created_at or _FAR_FUTURE
    return (priority_bucket, issue.created_at is None, created, issue.identifier)


def sort_for_dispatch(issues: list[Issue]) -> list[Issue]:
    return sorted(issues, key=sort_key)


def failure_backoff_ms(attempt: int, max_backoff_ms: int) -> int:
    attempt = max(1, attempt)
    exponent = min(attempt - 1, 32)  # avoid huge ints; the cap applies anyway
    return min(BASE_FAILURE_DELAY_MS * (2 ** exponent), max_backoff_ms)
