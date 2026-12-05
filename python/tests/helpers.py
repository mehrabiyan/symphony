"""Shared test helpers."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
from datetime import datetime, timezone

import yaml

from symphony.config import build_config
from symphony.issue import Issue
from symphony.trackers.base import TrackerAdapter, TrackerError
from symphony.workflow import parse_workflow_text

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE_CODEX = os.path.join(HERE, "fake_codex.py")


def fake_codex_command(mode: str, capture: str | None = None, extra: str = "") -> str:
    cmd = f"{sys.executable} {FAKE_CODEX} --mode {mode}"
    if capture:
        cmd += f" --capture {capture}"
    return cmd + (" " + extra if extra else "")


def make_issue(identifier="ABC-1", *, id=None, state="Todo", priority=None, created_at=None, labels=None,
               dispatchable=True, title=None, url=None, sub_issues=None, parent_identifier=None) -> Issue:
    return Issue(
        id=id or f"id-{identifier}",
        identifier=identifier,
        title=title or f"Title {identifier}",
        state=state,
        dispatchable=dispatchable,
        priority=priority,
        created_at=created_at,
        labels=labels or [],
        url=url,
        sub_issues=sub_issues or [],
        parent_identifier=parent_identifier,
    )


def config_from(front_matter: dict, prompt: str = "Work on {{ issue.identifier }}", directory: str | None = None):
    directory = directory or tempfile.mkdtemp(prefix="symphony-test-")
    text = "---\n" + yaml.safe_dump(front_matter) + "---\n" + prompt + "\n"
    path = os.path.join(directory, "WORKFLOW.md")
    with open(path, "w") as handle:
        handle.write(text)
    workflow = parse_workflow_text(text, path)
    return build_config(workflow)


def write_workflow(directory: str, front_matter: dict, prompt: str = "Work on {{ issue.identifier }}") -> str:
    path = os.path.join(directory, "WORKFLOW.md")
    with open(path, "w") as handle:
        handle.write("---\n" + yaml.safe_dump(front_matter) + "---\n" + prompt + "\n")
    return path


def write_issues(path: str, issues: list[dict]) -> None:
    with open(path, "w") as handle:
        yaml.safe_dump({"issues": issues}, handle, sort_keys=False)


def read_issues(path: str) -> list[dict]:
    with open(path) as handle:
        return yaml.safe_load(handle)["issues"]


def read_capture(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path) as handle:
        return [json.loads(line) for line in handle if line.strip()]


class FakeAdapter(TrackerAdapter):
    """In-memory adapter whose issues and failures tests control directly."""

    KIND = "fake"
    DEFAULT_ACTIVE_STATES = ("Todo", "In Progress")
    DEFAULT_TERMINAL_STATES = ("Done", "Cancelled")

    def __init__(self, config=None, issues=None):
        super().__init__(config)
        self.issues: dict[str, Issue] = {i.id: i for i in (issues or [])}
        self.fail_states = False
        self.fail_ids = False
        self.calls: list[tuple[str, list[str]]] = []

    def set(self, issue: Issue) -> None:
        self.issues[issue.id] = issue

    async def fetch_issues_by_states(self, state_names):
        self.calls.append(("states", list(state_names)))
        if self.fail_states:
            raise TrackerError("tracker_request", "boom")
        wanted = {s.strip().lower() for s in state_names}
        return [i for i in self.issues.values() if i.state.strip().lower() in wanted]

    async def fetch_issues_by_ids(self, issue_ids):
        self.calls.append(("ids", list(issue_ids)))
        if self.fail_ids:
            raise TrackerError("tracker_request", "boom")
        return [self.issues[i] for i in issue_ids if i in self.issues]


def ts(year=2026, month=1, day=1) -> datetime:
    return datetime(year, month, day, tzinfo=timezone.utc)


def dedent(text: str) -> str:
    return textwrap.dedent(text).lstrip()


def register_fake_adapter() -> None:
    from symphony.trackers import ADAPTERS

    ADAPTERS["fake"] = FakeAdapter
