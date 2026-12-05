"""Local file tracker adapter (`tracker.kind: file`).

Reads issues from a YAML or JSON file on every call so operators can edit the file live.
Intended for local development, demos and tests. Profile documented in README.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import threading
from datetime import datetime, timezone
from typing import Any

import yaml

from ..config import ConfigError, TrackerConfig, resolve_path
from ..issue import (
    BlockerRef,
    Issue,
    normalize_labels,
    normalize_state,
    parse_priority,
    parse_rfc3339,
    present_string,
)
from ..logutil import kv
from .base import SUBTASKS_TOOL_SPEC, TOOL_SUBTASKS, ToolResult, TrackerAdapter, TrackerError, unsupported_tool, validate_subtasks

log = logging.getLogger("symphony.tracker.file")

TOOL_GET = "tracker_get_issue"
TOOL_UPDATE = "tracker_update_issue"
TOOL_NAMES = (TOOL_GET, TOOL_UPDATE, TOOL_SUBTASKS)

TOOL_SPECS = [
    {
        "name": TOOL_GET,
        "description": "Read the current issue (state, description, labels and comments) from the tracker.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
    },
    {
        "name": TOOL_UPDATE,
        "description": (
            "Update the current issue in the tracker: optionally move it to another workflow state "
            "and/or append a comment. Only the issue this session is working on can be changed."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "state": {"type": "string", "description": "New workflow state name, e.g. 'Human Review' or 'Done'."},
                "comment": {"type": "string", "description": "Markdown comment to append to the issue."},
            },
        },
    },
    SUBTASKS_TOOL_SPEC,
]


class FileTrackerAdapter(TrackerAdapter):
    KIND = "file"
    DEFAULT_ACTIVE_STATES = ("Todo", "In Progress")
    DEFAULT_TERMINAL_STATES = ("Done", "Closed", "Cancelled", "Canceled", "Duplicate")

    _locks: dict[str, threading.Lock] = {}
    _locks_guard = threading.Lock()

    def __init__(self, config: TrackerConfig):
        super().__init__(config)
        self.path = self.resolve_file(config)
        self._terminal = {normalize_state(s) for s in config.terminal_states}

    @staticmethod
    def resolve_file(config: TrackerConfig) -> str:
        return resolve_path(config.provider.get("path"), config.workflow_dir, "")

    @classmethod
    def validate_config(cls, config: TrackerConfig) -> None:
        if not present_string(config.provider.get("path")):
            raise ConfigError("invalid_tracker_config", "file: `provider.path` is required")
        path = cls.resolve_file(config)
        if not os.path.isfile(path):
            raise ConfigError("invalid_tracker_config", f"file: issues file not found: {path}")

    # ------------------------------------------------------------------ io

    def _lock(self) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(self.path)
            if lock is None:
                lock = self._locks[self.path] = threading.Lock()
            return lock

    def _read_document(self) -> tuple[Any, list[Any]]:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                text = handle.read()
        except OSError as exc:
            raise TrackerError("tracker_request", f"cannot read issues file: {exc}") from exc
        try:
            document = json.loads(text) if self.path.endswith(".json") else yaml.safe_load(text)
        except (ValueError, yaml.YAMLError) as exc:
            raise TrackerError("tracker_response", f"issues file does not parse: {exc}") from exc
        if document is None:
            document = {"issues": []}
        records = document.get("issues") if isinstance(document, dict) else document
        if not isinstance(records, list):
            raise TrackerError("tracker_response", "issues file must be a list or a map with an `issues` list")
        return document, records

    def _write_document(self, document: Any) -> None:
        directory = os.path.dirname(self.path) or "."
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".symphony-issues-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                if self.path.endswith(".json"):
                    json.dump(document, handle, indent=2, default=str)
                    handle.write("\n")
                else:
                    yaml.safe_dump(document, handle, sort_keys=False, allow_unicode=True)
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    # ------------------------------------------------------------------ normalization

    @staticmethod
    def _live_states(records: list[Any]) -> dict[str, str]:
        """Current state of every record by id and identifier, so blockers reflect live state."""
        states: dict[str, str] = {}
        for record in records:
            if isinstance(record, dict) and isinstance(record.get("state"), str):
                for key in ("id", "identifier"):
                    if record.get(key) is not None:
                        states[str(record[key])] = record["state"]
        return states

    @staticmethod
    def _children(records: list[Any]) -> dict[str, list[dict[str, Any]]]:
        """Sub-issue records by their `parent` (an identifier or id)."""
        children: dict[str, list[dict[str, Any]]] = {}
        for record in records:
            if isinstance(record, dict) and record.get("parent") is not None:
                children.setdefault(str(record["parent"]), []).append(record)
        return children

    def normalize(self, record: Any, live_states: dict[str, str] | None = None,
                  children: dict[str, list[dict[str, Any]]] | None = None) -> Issue | None:
        live_states = live_states or {}
        children = children or {}
        if not isinstance(record, dict):
            return None
        values = {k: record.get(k) for k in ("id", "identifier", "title", "state")}
        values = {k: (str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v) for k, v in values.items()}
        if not all(present_string(v) for v in values.values()):
            return None
        explicit = record.get("dispatchable", True)
        if not isinstance(explicit, bool):
            return None
        blockers = []
        for blocker in record.get("blocked_by") or []:
            if isinstance(blocker, dict):
                blocker_id = _opt_str(blocker.get("id"))
                blocker_identifier = _opt_str(blocker.get("identifier"))
                state = live_states.get(blocker_id or "") or live_states.get(blocker_identifier or "")
                blockers.append(
                    BlockerRef(id=blocker_id, identifier=blocker_identifier, state=state or _opt_str(blocker.get("state")))
                )
        blocked = normalize_state(values["state"]) == "todo" and any(
            b.state is None or normalize_state(b.state) not in self._terminal for b in blockers
        )
        native_ref = record.get("native_ref")
        kids = children.get(values["identifier"], []) + (
            children.get(values["id"], []) if values["id"] != values["identifier"] else [])
        sub_issues = [
            BlockerRef(id=str(k["id"]) if k.get("id") is not None else None, identifier=_opt_str(k.get("identifier")),
                       state=_opt_str(k.get("state")), title=_opt_str(k.get("title")))
            for k in kids
        ]
        parent = record.get("parent")
        return Issue(
            id=values["id"],
            identifier=values["identifier"],
            title=values["title"],
            state=values["state"],
            dispatchable=explicit and not blocked,
            description=_opt_str(record.get("description")),
            priority=parse_priority(record.get("priority")),
            branch_name=_opt_str(record.get("branch_name")),
            url=_opt_str(record.get("url")),
            assignee_id=_opt_str(record.get("assignee_id")),
            labels=normalize_labels(record.get("labels")),
            blocked_by=blockers,
            sub_issues=sub_issues,
            parent_identifier=str(parent) if parent is not None else None,
            native_ref=native_ref if isinstance(native_ref, dict) else None,
            created_at=parse_rfc3339(record.get("created_at")),
            updated_at=parse_rfc3339(record.get("updated_at")),
        )

    # ------------------------------------------------------------------ reads

    async def fetch_issues_by_states(self, state_names: list[str]) -> list[Issue]:
        wanted = {normalize_state(s) for s in state_names}
        if not wanted:
            return []
        _, records = await asyncio.to_thread(self._read_document)
        out: list[Issue] = []
        malformed = 0
        live, children = self._live_states(records), self._children(records)
        for record in records:
            issue = self.normalize(record, live, children)
            if issue is None:
                malformed += 1
                continue
            if normalize_state(issue.state) in wanted:
                out.append(issue)
        if malformed:
            log.warning(kv(action="drop_malformed_issues", outcome="skipped", count=malformed))
        return out

    async def fetch_issues_by_ids(self, issue_ids: list[str]) -> list[Issue]:
        wanted = list(dict.fromkeys(issue_ids))
        if not wanted:
            return []
        _, records = await asyncio.to_thread(self._read_document)
        found: dict[str, Issue] = {}
        live, children = self._live_states(records), self._children(records)
        for record in records:
            record_id = record.get("id") if isinstance(record, dict) else None
            record_id = str(record_id) if record_id is not None else None
            if record_id not in wanted:
                continue
            issue = self.normalize(record, live, children)
            if issue is None:
                raise TrackerError("tracker_response", f"malformed requested issue record id={record_id}")
            found[issue.id] = issue
        return [found[i] for i in wanted if i in found]

    # ------------------------------------------------------------------ tools

    def agent_tool_specs(self) -> list[dict[str, Any]]:
        return TOOL_SPECS

    async def execute_agent_tool(self, name: str, arguments: Any, issue: Issue) -> ToolResult:
        if name not in TOOL_NAMES:
            return unsupported_tool(name, list(TOOL_NAMES))
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return ToolResult(False, {"error": {"message": "arguments must be an object"}})
        try:
            return await asyncio.to_thread(self._execute_locked, name, arguments, issue)
        except TrackerError as exc:
            return ToolResult(False, {"error": {"category": exc.category, "message": exc.message}})

    def _execute_locked(self, name: str, arguments: dict[str, Any], issue: Issue) -> ToolResult:
        with self._lock():
            return self._execute_sync(name, arguments, issue)

    def _execute_sync(self, name: str, arguments: dict[str, Any], issue: Issue) -> ToolResult:
        document, records = self._read_document()
        record = next(
            (r for r in records if isinstance(r, dict) and str(r.get("id")) == issue.id), None
        )
        if record is None:
            return ToolResult(False, {"error": {"message": f"issue {issue.identifier} is no longer in the tracker"}})
        if name == TOOL_GET:
            return ToolResult(True, record)
        if name == TOOL_SUBTASKS:
            return self._create_subtasks(document, records, record, arguments)
        state = arguments.get("state")
        comment = arguments.get("comment")
        if state is None and comment is None:
            return ToolResult(False, {"error": {"message": "provide `state` and/or `comment`"}})
        if state is not None and not present_string(state):
            return ToolResult(False, {"error": {"message": "`state` must be a non-empty string"}})
        if comment is not None and not present_string(comment):
            return ToolResult(False, {"error": {"message": "`comment` must be a non-empty string"}})
        now = datetime.now(timezone.utc).isoformat()
        if state is not None:
            record["state"] = state.strip()
        if comment is not None:
            record.setdefault("comments", [])
            if not isinstance(record["comments"], list):
                record["comments"] = []
            record["comments"].append({"at": now, "body": comment})
        record["updated_at"] = now
        self._write_document(document)
        return ToolResult(True, {"ok": True, "issue": {"id": issue.id, "identifier": issue.identifier, "state": record["state"]}})

    def _create_subtasks(self, document: Any, records: list[Any], record: dict[str, Any],
                         arguments: dict[str, Any]) -> ToolResult:
        plan, problem = validate_subtasks(arguments.get("subtasks"))
        if problem:
            return ToolResult(False, {"error": {"message": problem}})
        if record.get("parent") is not None:
            return ToolResult(False, {"error": {"message": "this issue is already a subtask; subtasks are not split again. Implement it."}})
        parent_keys = {str(record.get("id")), str(record.get("identifier"))}
        if any(isinstance(r, dict) and str(r.get("parent")) in parent_keys for r in records):
            return ToolResult(False, {"error": {"message": "this issue already has subtasks; it is not split twice"}})
        todo = self.config.active_states[0] if self.config.active_states else "Todo"
        labels = list(self.config.required_labels)
        now = datetime.now(timezone.utc).isoformat()
        created: dict[str, dict[str, Any]] = {}
        for index, task in enumerate(plan, start=1):
            new_id = f"{record.get('id')}.{index}"
            created[task["key"]] = {"id": new_id, "identifier": f"{record.get('identifier')}.{index}"}
        for task in plan:
            info = created[task["key"]]
            records.append({
                "id": info["id"], "identifier": info["identifier"], "title": task["title"], "state": todo,
                "description": task["body"], "parent": str(record.get("identifier")),
                "labels": list(dict.fromkeys(labels + task["labels"])),
                "blocked_by": [{"id": created[d]["id"], "identifier": created[d]["identifier"]} for d in task["depends_on"]],
                "created_at": now,
            })
        record.setdefault("comments", [])
        if isinstance(record["comments"], list):
            record["comments"].append({"at": now, "body": "Split into: " + ", ".join(c["identifier"] for c in created.values())})
        self._write_document(document)
        return ToolResult(True, {"ok": True, "subtasks": [created[t["key"]] | {"key": t["key"], "depends_on": t["depends_on"]} for t in plan],
                                 "next": "End your turn now. Other agents pick up the subtasks; you are brought back to integrate."})


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None
