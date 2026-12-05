"""Linear tracker adapter (`tracker.kind: linear`). Profile documented in README.md."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any

from ..config import ConfigError, TrackerConfig, env_ref_name, resolve_env_ref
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
from .base import ToolResult, TrackerAdapter, TrackerError, unsupported_tool

log = logging.getLogger("symphony.tracker.linear")

DEFAULT_ENDPOINT = "https://api.linear.app/graphql"
FALLBACK_ENV = "LINEAR_API_KEY"
PAGE_SIZE = 50

_ISSUE_FIELDS = """
        id
        identifier
        title
        description
        priority
        state { name }
        branchName
        url
        assignee { id }
        labels { nodes { name } }
        inverseRelations(first: $relationFirst) {
          nodes { type issue { id identifier state { name } } }
        }
        createdAt
        updatedAt
"""

QUERY_BY_STATES = (
    "query SymphonyLinearPoll($projectSlug: String!, $stateNames: [String!]!, $first: Int!, "
    "$relationFirst: Int!, $after: String) {\n"
    "  issues(filter: {project: {slugId: {eq: $projectSlug}}, state: {name: {in: $stateNames}}}, "
    "first: $first, after: $after) {\n"
    "    nodes {" + _ISSUE_FIELDS + "    }\n"
    "    pageInfo { hasNextPage endCursor }\n"
    "  }\n}"
)

QUERY_BY_IDS = (
    "query SymphonyLinearIssuesById($ids: [ID!]!, $projectSlug: String!, $first: Int!, "
    "$relationFirst: Int!) {\n"
    "  issues(filter: {id: {in: $ids}, project: {slugId: {eq: $projectSlug}}}, first: $first) {\n"
    "    nodes {" + _ISSUE_FIELDS + "    }\n"
    "  }\n}"
)

QUERY_VIEWER = "query SymphonyLinearViewer { viewer { id } }"

GRAPHQL_TOOL = "linear_graphql"
GRAPHQL_TOOL_SPEC = {
    "name": GRAPHQL_TOOL,
    "description": (
        "Execute a raw GraphQL query or mutation against Linear using Symphony's configured auth. "
        "Use it to read the current issue, post comments, and move the issue between workflow states."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {
            "query": {"type": "string", "description": "GraphQL query or mutation document."},
            "variables": {
                "type": ["object", "null"],
                "description": "Optional GraphQL variables object.",
                "additionalProperties": True,
            },
        },
    },
}


class LinearAdapter(TrackerAdapter):
    KIND = "linear"
    DEFAULT_ACTIVE_STATES = ("Todo", "In Progress")
    DEFAULT_TERMINAL_STATES = ("Closed", "Cancelled", "Canceled", "Duplicate", "Done")

    def __init__(self, config: TrackerConfig, *, transport=None):
        super().__init__(config)
        provider = config.provider
        self.endpoint = provider.get("endpoint") or DEFAULT_ENDPOINT
        self.project_slug = provider.get("project_slug")
        self.assignee = provider.get("assignee")
        self.timeout_s = float(provider.get("request_timeout_ms") or 30_000) / 1000.0
        self._api_key = self.resolve_api_key(provider)
        self._transport = transport or self._urllib_transport
        self._viewer_id: str | None = None
        self._terminal = {normalize_state(s) for s in config.terminal_states}

    # ------------------------------------------------------------------ config

    @staticmethod
    def resolve_api_key(provider: dict[str, Any]) -> str | None:
        if "api_key" in provider and provider.get("api_key") is not None:
            value = resolve_env_ref(provider.get("api_key"))
        else:
            value = os.environ.get(FALLBACK_ENV) or None
        return value if present_string(value) else None

    @classmethod
    def validate_config(cls, config: TrackerConfig) -> None:
        provider = config.provider
        endpoint = provider.get("endpoint", DEFAULT_ENDPOINT)
        if not present_string(endpoint):
            raise ConfigError("invalid_tracker_config", "linear: `provider.endpoint` must be a non-empty URL")
        if not present_string(provider.get("project_slug")):
            raise ConfigError("invalid_tracker_config", "linear: `provider.project_slug` is required")
        assignee = provider.get("assignee")
        if assignee is not None and not present_string(assignee):
            raise ConfigError("invalid_tracker_config", "linear: `provider.assignee` must be a non-empty string")
        if cls.resolve_api_key(provider) is None:
            raise ConfigError(
                "missing_tracker_secret",
                "linear: API key missing (set `provider.api_key: $VAR` or LINEAR_API_KEY)",
            )

    def secret_environment_names(self) -> list[str]:
        names = [FALLBACK_ENV]
        ref = env_ref_name(self.config.provider.get("api_key"))
        if ref and ref not in names:
            names.append(ref)
        return names

    # ------------------------------------------------------------------ transport

    def _urllib_transport(self, payload: dict[str, Any]) -> tuple[int, str]:
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint,
            data=data,
            method="POST",
            headers={"Authorization": self._api_key or "", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace") if exc.fp else ""
            return exc.code, body

    async def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """POST a GraphQL document. Returns the decoded body (which may contain `errors`)."""
        if not self._api_key:
            raise TrackerError("missing_tracker_secret", "linear API key is not configured")
        payload = {"query": query, "variables": variables or {}}
        try:
            status, body = await asyncio.to_thread(self._transport, payload)
        except TrackerError:
            raise
        except Exception as exc:  # network failures, timeouts
            raise TrackerError("tracker_request", f"linear request failed: {exc}") from exc
        if status == 429:
            raise TrackerError("tracker_rate_limited", "linear rate limit (HTTP 429)")
        if status != 200:
            raise TrackerError("tracker_status", f"linear returned HTTP {status}: {body[:300]}")
        try:
            decoded = json.loads(body)
        except (TypeError, ValueError) as exc:
            raise TrackerError("tracker_response", "linear returned non-JSON body") from exc
        if not isinstance(decoded, dict):
            raise TrackerError("tracker_response", "linear returned a non-object body")
        return decoded

    @staticmethod
    def _raise_graphql_errors(body: dict[str, Any]) -> None:
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            codes = {
                (e.get("extensions") or {}).get("code") for e in errors if isinstance(e, dict)
            }
            message = "; ".join(str(e.get("message")) for e in errors if isinstance(e, dict))[:500]
            if "RATELIMITED" in codes:
                raise TrackerError("tracker_rate_limited", f"linear rate limited: {message}")
            raise TrackerError("tracker_response", f"linear GraphQL errors: {message}")

    # ------------------------------------------------------------------ routing

    async def _assignee_match(self) -> str | None:
        if not present_string(self.assignee):
            return None
        value = self.assignee.strip()
        if value.lower() != "me":
            return value
        if self._viewer_id is None:
            body = await self.graphql(QUERY_VIEWER)
            self._raise_graphql_errors(body)
            viewer = (body.get("data") or {}).get("viewer") or {}
            if not present_string(viewer.get("id")):
                raise TrackerError("tracker_response", "linear viewer identity missing")
            self._viewer_id = viewer["id"]
        return self._viewer_id

    # ------------------------------------------------------------------ reads

    async def fetch_issues_by_states(self, state_names: list[str]) -> list[Issue]:
        states = list(dict.fromkeys(str(s) for s in state_names))
        if not states:
            return []
        assignee = await self._assignee_match()
        issues: list[Issue] = []
        seen: set[str] = set()
        cursor: str | None = None
        while True:
            body = await self.graphql(
                QUERY_BY_STATES,
                {
                    "projectSlug": self.project_slug,
                    "stateNames": states,
                    "first": PAGE_SIZE,
                    "relationFirst": PAGE_SIZE,
                    "after": cursor,
                },
            )
            self._raise_graphql_errors(body)
            connection = ((body.get("data") or {}).get("issues")) if isinstance(body.get("data"), dict) else None
            if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
                raise TrackerError("tracker_response", "linear issues payload has unexpected shape")
            malformed = 0
            for node in connection["nodes"]:
                issue = self.normalize(node, assignee)
                if issue is None:
                    malformed += 1
                    continue
                if issue.id not in seen:
                    seen.add(issue.id)
                    issues.append(issue)
            if malformed:
                log.warning(kv(action="drop_malformed_issues", outcome="skipped", count=malformed))
            page = connection.get("pageInfo") or {}
            if page.get("hasNextPage") is True:
                cursor = page.get("endCursor")
                if not present_string(cursor):
                    raise TrackerError("tracker_pagination", "linear hasNextPage without endCursor")
                continue
            return issues

    async def fetch_issues_by_ids(self, issue_ids: list[str]) -> list[Issue]:
        ids = list(dict.fromkeys(issue_ids))
        if not ids:
            return []
        assignee = await self._assignee_match()
        found: dict[str, Issue] = {}
        for start in range(0, len(ids), PAGE_SIZE):
            batch = ids[start : start + PAGE_SIZE]
            body = await self.graphql(
                QUERY_BY_IDS,
                {"ids": batch, "projectSlug": self.project_slug, "first": len(batch), "relationFirst": PAGE_SIZE},
            )
            self._raise_graphql_errors(body)
            connection = ((body.get("data") or {}).get("issues")) if isinstance(body.get("data"), dict) else None
            if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
                raise TrackerError("tracker_response", "linear issues payload has unexpected shape")
            for node in connection["nodes"]:
                issue = self.normalize(node, assignee)
                if issue is None:
                    raise TrackerError("tracker_response", "linear returned a malformed requested issue")
                found[issue.id] = issue
        return [found[i] for i in ids if i in found]

    # ------------------------------------------------------------------ normalization

    def normalize(self, node: Any, assignee_match: str | None = None) -> Issue | None:
        if not isinstance(node, dict):
            return None
        state = (node.get("state") or {}).get("name") if isinstance(node.get("state"), dict) else None
        if not all(present_string(v) for v in (node.get("id"), node.get("identifier"), node.get("title"), state)):
            return None
        assignee = node.get("assignee") if isinstance(node.get("assignee"), dict) else None
        assignee_id = assignee.get("id") if assignee and isinstance(assignee.get("id"), str) else None
        blockers = self._blockers(node)
        labels_raw = []
        labels = node.get("labels")
        if isinstance(labels, dict) and isinstance(labels.get("nodes"), list):
            labels_raw = [n.get("name") for n in labels["nodes"] if isinstance(n, dict)]
        dispatchable = self._assigned(assignee_id, assignee_match) and not self._blocked(state, blockers)
        description = node.get("description")
        return Issue(
            id=node["id"],
            identifier=node["identifier"],
            title=node["title"],
            state=state,
            dispatchable=dispatchable,
            description=description if isinstance(description, str) else None,
            priority=parse_priority(node.get("priority")),
            branch_name=node.get("branchName") if isinstance(node.get("branchName"), str) else None,
            url=node.get("url") if isinstance(node.get("url"), str) else None,
            assignee_id=assignee_id,
            labels=normalize_labels(labels_raw),
            blocked_by=blockers,
            native_ref=None,
            created_at=parse_rfc3339(node.get("createdAt")),
            updated_at=parse_rfc3339(node.get("updatedAt")),
        )

    @staticmethod
    def _blockers(node: dict[str, Any]) -> list[BlockerRef]:
        relations = node.get("inverseRelations")
        if not isinstance(relations, dict) or not isinstance(relations.get("nodes"), list):
            return []
        out = []
        for relation in relations["nodes"]:
            if not isinstance(relation, dict) or not isinstance(relation.get("type"), str):
                continue
            if relation["type"].strip().lower() != "blocks" or not isinstance(relation.get("issue"), dict):
                continue
            blocker = relation["issue"]
            state = blocker.get("state")
            out.append(
                BlockerRef(
                    id=blocker.get("id") if isinstance(blocker.get("id"), str) else None,
                    identifier=blocker.get("identifier") if isinstance(blocker.get("identifier"), str) else None,
                    state=state.get("name") if isinstance(state, dict) and isinstance(state.get("name"), str) else None,
                )
            )
        return out

    @staticmethod
    def _assigned(assignee_id: str | None, match: str | None) -> bool:
        if match is None:
            return True
        return assignee_id is not None and assignee_id.strip() == match

    def _blocked(self, state: str, blockers: list[BlockerRef]) -> bool:
        if normalize_state(state) != "todo":
            return False
        return any(b.state is None or normalize_state(b.state) not in self._terminal for b in blockers)

    # ------------------------------------------------------------------ tools

    def agent_tool_specs(self) -> list[dict[str, Any]]:
        return [GRAPHQL_TOOL_SPEC]

    async def execute_agent_tool(self, name: str, arguments: Any, issue: Issue) -> ToolResult:
        if name != GRAPHQL_TOOL:
            return unsupported_tool(name, [GRAPHQL_TOOL])
        if isinstance(arguments, str):
            query, variables = arguments.strip(), {}
        elif isinstance(arguments, dict):
            query = arguments.get("query")
            variables = arguments.get("variables") or {}
        else:
            return ToolResult(False, {"error": {"message": "arguments must be an object with `query`"}})
        if not isinstance(query, str) or not query.strip():
            return ToolResult(False, {"error": {"message": "`query` must be a non-empty GraphQL document"}})
        if not isinstance(variables, dict):
            return ToolResult(False, {"error": {"message": "`variables` must be an object"}})
        try:
            body = await self.graphql(query.strip(), variables)
        except TrackerError as exc:
            return ToolResult(False, {"error": {"category": exc.category, "message": exc.message}})
        success = not (isinstance(body.get("errors"), list) and body["errors"])
        return ToolResult(success, body)
