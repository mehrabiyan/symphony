"""Tracker adapter contract (SPEC section 11)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar

from ..config import TrackerConfig
from ..issue import Issue, present_string

TOOL_SUBTASKS = "tracker_create_subtasks"
MAX_SUBTASKS = 20

# Shared by adapters that support teamwork (see symphony/teamwork.py).
SUBTASKS_TOOL_SPEC: dict[str, Any] = {
    "name": TOOL_SUBTASKS,
    "description": (
        "Split the current issue across a team of agents: create its subtasks as GitHub sub-issues on "
        "the same board, ready for other agents to pick up in parallel. Use `depends_on` only when a "
        "subtask needs another one's code first; it then starts after that one is finished. Call it "
        "once with the whole plan. Subtasks cannot be split again."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["subtasks"],
        "properties": {
            "subtasks": {
                "type": "array",
                "minItems": 2,
                "maxItems": MAX_SUBTASKS,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["key", "title", "body"],
                    "properties": {
                        "key": {"type": "string", "description": "Short unique key, e.g. 'client', used by depends_on."},
                        "title": {"type": "string", "description": "Issue title."},
                        "body": {
                            "type": "string",
                            "description": (
                                "Self-contained Markdown brief for an agent with no other context: goal, "
                                "scope and non-goals, files/areas, conventions, acceptance criteria, how to test."
                            ),
                        },
                        "depends_on": {"type": "array", "items": {"type": "string"},
                                       "description": "Keys of subtasks that must be finished first."},
                        "labels": {"type": "array", "items": {"type": "string"},
                                   "description": "Extra existing repository labels, e.g. 'small'."},
                    },
                },
            },
        },
    },
}


class TrackerError(Exception):
    """Portable adapter error: `category` is one of SPEC 11.4 categories."""

    def __init__(self, category: str, message: str, *, retry_after_ms: int | None = None):
        super().__init__(f"{category}: {message}")
        self.category = category
        self.message = message
        self.retry_after_ms = retry_after_ms


@dataclass
class ToolResult:
    success: bool
    output: Any

    def text(self) -> str:
        import json

        if isinstance(self.output, str):
            return self.output
        return json.dumps(self.output, indent=2, default=str)


class TrackerAdapter:
    """Base class. Subclasses implement the two required reads and optional tools."""

    KIND: ClassVar[str] = ""
    DEFAULT_ACTIVE_STATES: ClassVar[tuple[str, ...]] = ()
    DEFAULT_TERMINAL_STATES: ClassVar[tuple[str, ...]] = ()

    def __init__(self, config: TrackerConfig):
        self.config = config

    @classmethod
    def validate_config(cls, config: TrackerConfig) -> None:  # pragma: no cover - interface
        """Raise ConfigError if `config.provider` is unusable."""

    async def fetch_issues_by_states(self, state_names: list[str]) -> list[Issue]:
        raise NotImplementedError

    async def fetch_issues_by_ids(self, issue_ids: list[str]) -> list[Issue]:
        raise NotImplementedError

    # ---- optional housekeeping hooks (no-ops unless an adapter needs them)
    async def sync(self) -> None:
        """Called once per poll before candidates are fetched; must be safe to fail."""
        return None

    async def mark_started(self, issue: Issue) -> Issue:
        """Called when an agent starts on `issue`; may move it to an in-progress state."""
        return issue

    # ---- optional provider-native agent tool extension (SPEC 10.5)
    def agent_tool_specs(self) -> list[dict[str, Any]]:
        return []

    def secret_environment_names(self) -> list[str]:
        return []

    async def execute_agent_tool(self, name: str, arguments: Any, issue: Issue) -> ToolResult:
        return unsupported_tool(name, [spec["name"] for spec in self.agent_tool_specs()])

    async def close(self) -> None:
        return None


def unsupported_tool(name: Any, supported: list[str]) -> ToolResult:
    return ToolResult(
        success=False,
        output={"error": {"message": f"Unsupported dynamic tool: {name!r}.", "supportedTools": supported}},
    )


def validate_subtasks(raw: Any) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(raw, list) or not (2 <= len(raw) <= MAX_SUBTASKS):
        return [], f"`subtasks` must be a list of 2 to {MAX_SUBTASKS} items"
    plan: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            return [], f"subtasks[{index}] must be an object"
        key, title, body = item.get("key"), item.get("title"), item.get("body")
        if not (present_string(key) and present_string(title) and present_string(body)):
            return [], f"subtasks[{index}] needs non-empty `key`, `title` and `body`"
        deps = item.get("depends_on") or []
        labels = item.get("labels") or []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            return [], f"subtasks[{index}].depends_on must be a list of keys"
        if not isinstance(labels, list) or not all(isinstance(l, str) for l in labels):
            return [], f"subtasks[{index}].labels must be a list of label names"
        plan.append({"key": key.strip(), "title": title.strip()[:250], "body": body.strip(),
                     "depends_on": list(dict.fromkeys(d.strip() for d in deps)), "labels": labels})
    keys = [t["key"] for t in plan]
    if len(set(keys)) != len(keys):
        return [], "subtask keys must be unique"
    for task in plan:
        unknown = [d for d in task["depends_on"] if d not in keys or d == task["key"]]
        if unknown:
            return [], f"subtask {task['key']!r} depends on unknown or itself: {unknown}"
    # Reject cycles: they would block each other forever.
    deps = {t["key"]: set(t["depends_on"]) for t in plan}
    done: set[str] = set()
    while len(done) < len(keys):
        ready = [k for k in keys if k not in done and deps[k] <= done]
        if not ready:
            return [], "subtask dependencies form a cycle"
        done.update(ready)
    return plan, None
