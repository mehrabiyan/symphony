"""GitHub tracker adapter (`tracker.kind: github`). Profile documented in README.md.

Issues come from a GitHub Projects (v2) board. An issue's workflow state is the name of its
single-select status field option (the board column), so the board is the kanban humans and the
agent share. Draft items, pull requests and archived items are ignored.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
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
from .base import (
    SUBTASKS_TOOL_SPEC,
    TOOL_SUBTASKS,
    ToolResult,
    TrackerAdapter,
    TrackerError,
    unsupported_tool,
    validate_subtasks,
)

log = logging.getLogger("symphony.tracker.github")

DEFAULT_ENDPOINT = "https://api.github.com/graphql"
FALLBACK_ENVS = ("GITHUB_TOKEN", "GH_TOKEN")
DEFAULT_STATUS_FIELD = "Status"
PAGE_SIZE = 50
NO_STATUS = "No Status"
OPEN_BLOCKER_STATE = "Open"
CANCEL_STATES = {"cancelled", "canceled", "duplicate", "won't do", "wont do", "not planned"}
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
COMMENTS_SHOWN = 30
INVITATION_EVERY = 10  # polls between repository-invitation checks

TOOL_GET = "tracker_get_issue"
TOOL_UPDATE = "tracker_update_issue"
TOOL_NAMES = (TOOL_GET, TOOL_UPDATE, TOOL_SUBTASKS)

TOOL_SPECS = [
    {
        "name": TOOL_GET,
        "description": (
            "Read the current GitHub issue: board status, title, body, labels, assignees, the latest "
            "comments, and the status names the board allows."
        ),
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
    },
    {
        "name": TOOL_UPDATE,
        "description": (
            "Update the current GitHub issue: optionally post a Markdown comment and/or move its card to "
            "another board status (e.g. 'In Progress', 'Done'). Moving to a terminal status closes the "
            "issue; moving a closed issue to an active status reopens it. Only the issue this session is "
            "working on can be changed."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "state": {"type": "string", "description": "Board status (column) name, e.g. 'In Progress' or 'Done'."},
                "comment": {"type": "string", "description": "Markdown comment to post on the issue."},
            },
        },
    },
    SUBTASKS_TOOL_SPEC,
]

# ---------------------------------------------------------------- GraphQL documents


def _field_value(alias: str, var: str) -> str:
    return (
        f"        {alias}: fieldValueByName(name: ${var}) {{\n"
        "          ... on ProjectV2ItemFieldSingleSelectValue { name optionId }\n"
        "          ... on ProjectV2ItemFieldNumberValue { number }\n"
        "        }\n"
    )


def _item_fields(with_priority: bool) -> str:
    return (
        "        id\n"
        "        isArchived\n"
        "        project { id }\n"
        + _field_value("status", "status")
        + (_field_value("priority", "priority") if with_priority else "")
        + """        content {
          __typename
          ... on Issue {
            id number title body url state stateReason createdAt updatedAt
            repository { name nameWithOwner }
            labels(first: 20) { nodes { name } }
            assignees(first: 10) { nodes { login } }
            blockedBy(first: 10) { nodes { id number state stateReason repository { name } } }
            parent { id number title repository { name } }
            subIssues(first: 50) { nodes { id number title state stateReason repository { name } } }
          }
        }
"""
    )


def _vars(with_priority: bool) -> str:
    return "$status: String!" + (", $priority: String!" if with_priority else "")


def query_items(with_priority: bool) -> str:
    return (
        f"query SymphonyGitHubItems($project: ID!, {_vars(with_priority)}, $first: Int!, $after: String, "
        "$query: String) {\n"
        "  node(id: $project) {\n"
        "    ... on ProjectV2 {\n"
        "      items(first: $first, after: $after, query: $query) {\n"
        "        nodes {\n" + _item_fields(with_priority) + "        }\n"
        "        pageInfo { hasNextPage endCursor }\n"
        "      }\n"
        "    }\n"
        "  }\n}"
    )


def query_items_by_id(with_priority: bool) -> str:
    return (
        f"query SymphonyGitHubItemsById($ids: [ID!]!, {_vars(with_priority)}) {{\n"
        "  nodes(ids: $ids) {\n"
        "    __typename\n"
        "    ... on ProjectV2Item {\n" + _item_fields(with_priority) + "    }\n"
        "  }\n}"
    )


_FIELD_CONFIG = (
    "{ __typename ... on ProjectV2SingleSelectField { id name options { id name } } "
    "... on ProjectV2Field { id name dataType } }"
)


def query_project(with_priority: bool) -> str:
    return (
        f"query SymphonyGitHubProject($owner: String!, $number: Int!, {_vars(with_priority)}) {{\n"
        "  repositoryOwner(login: $owner) {\n"
        "    login\n"
        "    ... on ProjectV2Owner {\n"
        "      projectV2(number: $number) {\n"
        "        id title url\n"
        f"        statusField: field(name: $status) {_FIELD_CONFIG}\n"
        + (f"        priorityField: field(name: $priority) {_FIELD_CONFIG}\n" if with_priority else "")
        + "      }\n"
        "    }\n"
        "  }\n}"
    )


QUERY_VIEWER = "query SymphonyGitHubViewer { viewer { login } }"

QUERY_BLOCKERS = """query SymphonyGitHubBlockers($ids: [ID!]!, $status: String!) {
  nodes(ids: $ids) {
    ... on Issue {
      id state stateReason
      projectItems(first: 10) {
        nodes { project { id } status: fieldValueByName(name: $status) { ... on ProjectV2ItemFieldSingleSelectValue { name } } }
      }
    }
  }
}"""

QUERY_ISSUE_DETAIL = """query SymphonyGitHubIssueDetail($id: ID!, $comments: Int!) {
  node(id: $id) {
    ... on Issue {
      number title body url state stateReason
      repository { nameWithOwner }
      labels(first: 50) { nodes { name } }
      assignees(first: 20) { nodes { login } }
      comments(last: $comments) { totalCount nodes { author { login } createdAt body } }
    }
  }
}"""

QUERY_SUBTASK_CONTEXT = """query SymphonyGitHubSubtaskContext($id: ID!) {
  node(id: $id) {
    ... on Issue {
      id number title
      repository { id nameWithOwner labels(first: 100) { nodes { id name } } }
      parent { id }
      subIssues(first: 1) { totalCount }
    }
  }
}"""

QUERY_USER_ID = """query SymphonyGitHubUserId($login: String!) { user(login: $login) { id } }"""
QUERY_VIEWER_ID = "query SymphonyGitHubViewerId { viewer { id login } }"

MUTATION_CREATE_ISSUE = """mutation SymphonyGitHubCreateIssue($repo: ID!, $title: String!, $body: String!, $labels: [ID!],
                                                       $parent: ID, $assignees: [ID!]) {
  createIssue(input: {repositoryId: $repo, title: $title, body: $body, labelIds: $labels,
                      parentIssueId: $parent, assigneeIds: $assignees}) { issue { id number url } }
}"""

MUTATION_ADD_ITEM = """mutation SymphonyGitHubAddItem($project: ID!, $content: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $content}) { item { id } }
}"""

MUTATION_BLOCKED_BY = """mutation SymphonyGitHubBlockedBy($issue: ID!, $blocker: ID!) {
  addBlockedBy(input: {issueId: $issue, blockingIssueId: $blocker}) { issue { id } }
}"""

QUERY_ASSIGNED = """query SymphonyGitHubAssigned($search: String!, $status: String!, $first: Int!, $after: String) {
  search(query: $search, type: ISSUE, first: $first, after: $after) {
    nodes {
      ... on Issue {
        id number state
        repository { nameWithOwner }
        projectItems(first: 20) {
          nodes { id project { id } status: fieldValueByName(name: $status) { ... on ProjectV2ItemFieldSingleSelectValue { name } } }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}"""

MUTATION_COMMENT = """mutation SymphonyGitHubComment($subject: ID!, $body: String!) {
  addComment(input: {subjectId: $subject, body: $body}) { commentEdge { node { url } } }
}"""

MUTATION_STATUS = """mutation SymphonyGitHubMove($project: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field,
                                        value: {singleSelectOptionId: $option}}) { projectV2Item { id } }
}"""

MUTATION_CLOSE = """mutation SymphonyGitHubClose($id: ID!, $reason: IssueClosedStateReason) {
  closeIssue(input: {issueId: $id, stateReason: $reason}) { issue { state } }
}"""

MUTATION_REOPEN = """mutation SymphonyGitHubReopen($id: ID!) {
  reopenIssue(input: {issueId: $id}) { issue { state } }
}"""


@dataclass
class ProjectMeta:
    id: str
    url: str | None
    status_field_id: str
    status_options: dict[str, tuple[str, str]]  # normalized name -> (option id, display name)
    priority_option_ids: list[str] = field(default_factory=list)


class GitHubAdapter(TrackerAdapter):
    KIND = "github"
    DEFAULT_ACTIVE_STATES = ("Todo", "In Progress")
    DEFAULT_TERMINAL_STATES = ("Done", "Closed", "Cancelled", "Canceled", "Duplicate")

    def __init__(self, config: TrackerConfig, *, transport=None, rest_transport=None):
        super().__init__(config)
        provider = config.provider
        self.endpoint = provider.get("endpoint") or DEFAULT_ENDPOINT
        self.project_owner = str(provider.get("project_owner") or "").strip()
        self.project_number = _int(provider.get("project_number"))
        repo = provider.get("repo")
        self.repo = repo.strip().lower() if present_string(repo) else None
        self.status_field = (provider.get("status_field") or DEFAULT_STATUS_FIELD).strip()
        priority_field = provider.get("priority_field")
        self.priority_field = priority_field.strip() if present_string(priority_field) else None
        self.assignee = provider.get("assignee")
        close = provider.get("close_on_terminal", True)
        self.close_on_terminal = close if isinstance(close, bool) else True
        self.timeout_s = float(provider.get("request_timeout_ms") or 30_000) / 1000.0
        self._token = self.resolve_token(provider)
        self._transport = transport or self._urllib_transport
        self._meta: ProjectMeta | None = None
        self._viewer_login: str | None = None
        owners = provider.get("allowed_owners")
        self.allowed_owners = (
            {o.strip().lower() for o in owners if isinstance(o, str) and o.strip()} if isinstance(owners, list) else None
        )
        auto_add = provider.get("auto_add")
        self.auto_add = auto_add if isinstance(auto_add, bool) else present_string(self.assignee)
        accept = provider.get("accept_invitations")
        self.accept_invitations = accept if isinstance(accept, bool) else bool(self.allowed_owners)
        sync_columns = provider.get("sync_columns", True)
        self.sync_columns = sync_columns if isinstance(sync_columns, bool) else True
        self._rest_transport = rest_transport or self._urllib_rest
        self._sync_count = 0
        self._terminal_spelling = {normalize_state(s): s for s in config.terminal_states}
        self._terminal = set(self._terminal_spelling)

    # ------------------------------------------------------------------ config

    @staticmethod
    def resolve_token(provider: dict[str, Any]) -> str | None:
        if "token" in provider and provider.get("token") is not None:
            value = resolve_env_ref(provider.get("token"))
        else:
            value = next((os.environ[n] for n in FALLBACK_ENVS if os.environ.get(n)), None)
        return value if present_string(value) else None

    @classmethod
    def validate_config(cls, config: TrackerConfig) -> None:
        provider = config.provider
        if not present_string(provider.get("endpoint", DEFAULT_ENDPOINT)):
            raise ConfigError("invalid_tracker_config", "github: `provider.endpoint` must be a non-empty URL")
        if not present_string(provider.get("project_owner")):
            raise ConfigError("invalid_tracker_config", "github: `provider.project_owner` (user or org login) is required")
        number = _int(provider.get("project_number"))
        if number is None or number < 1:
            raise ConfigError("invalid_tracker_config", "github: `provider.project_number` must be a positive integer")
        repo = provider.get("repo")
        if repo is not None and not (isinstance(repo, str) and REPO_RE.match(repo.strip())):
            raise ConfigError("invalid_tracker_config", "github: `provider.repo` must look like `owner/name`")
        for key in ("status_field", "priority_field", "assignee"):
            value = provider.get(key)
            if value is not None and not present_string(value):
                raise ConfigError("invalid_tracker_config", f"github: `provider.{key}` must be a non-empty string")
        for key in ("close_on_terminal", "auto_add", "accept_invitations", "sync_columns"):
            flag = provider.get(key)
            if flag is not None and not isinstance(flag, bool):
                raise ConfigError("invalid_tracker_config", f"github: `provider.{key}` must be true or false")
        owners = provider.get("allowed_owners")
        if owners is not None and not (
            isinstance(owners, list) and owners and all(isinstance(o, str) and o.strip() for o in owners)
        ):
            raise ConfigError("invalid_tracker_config", "github: `provider.allowed_owners` must be a list of logins")
        if provider.get("accept_invitations") is True and not owners:
            raise ConfigError("invalid_tracker_config",
                              "github: `provider.accept_invitations` needs `allowed_owners` (never accept from anyone)")
        if cls.resolve_token(provider) is None:
            raise ConfigError(
                "missing_tracker_secret",
                "github: token missing (set `provider.token: $VAR`, GITHUB_TOKEN or GH_TOKEN)",
            )

    def secret_environment_names(self) -> list[str]:
        names = list(FALLBACK_ENVS)
        ref = env_ref_name(self.config.provider.get("token"))
        if ref and ref not in names:
            names.append(ref)
        return names

    # ------------------------------------------------------------------ transport

    def _urllib_transport(self, payload: dict[str, Any]) -> tuple[int, str]:
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"bearer {self._token or ''}",
                "Content-Type": "application/json",
                "User-Agent": "symphony-github-tracker",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace") if exc.fp else ""
            return exc.code, body

    async def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """POST a GraphQL document. Returns the decoded body (which may contain `errors`)."""
        if not self._token:
            raise TrackerError("missing_tracker_secret", "github token is not configured")
        payload = {"query": query, "variables": variables or {}}
        try:
            status, body = await asyncio.to_thread(self._transport, payload)
        except TrackerError:
            raise
        except Exception as exc:  # network failures, timeouts
            raise TrackerError("tracker_request", f"github request failed: {exc}") from exc
        if status == 429 or (status == 403 and "rate limit" in (body or "").lower()):
            raise TrackerError("tracker_rate_limited", f"github rate limit (HTTP {status})")
        if status != 200:
            raise TrackerError("tracker_status", f"github returned HTTP {status}: {(body or '')[:300]}")
        try:
            decoded = json.loads(body)
        except (TypeError, ValueError) as exc:
            raise TrackerError("tracker_response", "github returned non-JSON body") from exc
        if not isinstance(decoded, dict):
            raise TrackerError("tracker_response", "github returned a non-object body")
        return decoded

    @staticmethod
    def _raise_graphql_errors(body: dict[str, Any], *, allow_not_found: bool = False) -> None:
        errors = body.get("errors")
        if not isinstance(errors, list) or not errors:
            return
        errors = [e for e in errors if isinstance(e, dict)]
        types = {e.get("type") for e in errors}
        if allow_not_found and types <= {"NOT_FOUND"}:
            return
        message = "; ".join(str(e.get("message")) for e in errors)[:500]
        if "RATE_LIMITED" in types:
            raise TrackerError("tracker_rate_limited", f"github rate limited: {message}")
        if "INSUFFICIENT_SCOPES" in types:
            raise TrackerError(
                "tracker_status",
                "github token lacks a required scope (Projects need `project`, e.g. "
                f"`gh auth refresh -s project`): {message}",
            )
        raise TrackerError("tracker_response", f"github GraphQL errors: {message}")

    async def _query(self, query: str, variables: dict[str, Any], *, allow_not_found: bool = False) -> dict[str, Any]:
        body = await self.graphql(query, variables)
        self._raise_graphql_errors(body, allow_not_found=allow_not_found)
        data = body.get("data")
        if not isinstance(data, dict):
            raise TrackerError("tracker_response", "github response has no `data` object")
        return data

    def _field_vars(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status_field}
        if self.priority_field:
            out["priority"] = self.priority_field
        return out

    # ------------------------------------------------------------------ project + routing

    async def _project(self, *, refresh: bool = False) -> ProjectMeta:
        if self._meta is not None and not refresh:
            return self._meta
        data = await self._query(
            query_project(bool(self.priority_field)),
            {"owner": self.project_owner, "number": self.project_number, **self._field_vars()},
            allow_not_found=True,
        )
        owner = data.get("repositoryOwner")
        if not isinstance(owner, dict):
            raise TrackerError("tracker_response", f"github owner {self.project_owner!r} not found or not visible")
        project = owner.get("projectV2")
        if not isinstance(project, dict) or not present_string(project.get("id")):
            raise TrackerError(
                "tracker_response",
                f"github project #{self.project_number} of {self.project_owner!r} not found "
                "(check the number and that the token has the `read:project`/`project` scope)",
            )
        status = project.get("statusField")
        if not isinstance(status, dict) or status.get("__typename") != "ProjectV2SingleSelectField":
            raise TrackerError(
                "tracker_response", f"github project has no single-select field named {self.status_field!r}"
            )
        options: dict[str, tuple[str, str]] = {}
        for option in status.get("options") or []:
            if isinstance(option, dict) and present_string(option.get("id")) and present_string(option.get("name")):
                options.setdefault(normalize_state(option["name"]), (option["id"], option["name"]))
        priority_ids: list[str] = []
        priority = project.get("priorityField")
        if self.priority_field:
            if not isinstance(priority, dict) or not priority.get("__typename"):
                raise TrackerError("tracker_response", f"github project has no field named {self.priority_field!r}")
            for option in priority.get("options") or []:
                if isinstance(option, dict) and present_string(option.get("id")):
                    priority_ids.append(option["id"])
        self._meta = ProjectMeta(
            id=project["id"],
            url=project.get("url") if isinstance(project.get("url"), str) else None,
            status_field_id=status["id"],
            status_options=options,
            priority_option_ids=priority_ids,
        )
        return self._meta

    async def _assignee_match(self) -> str | None:
        if not present_string(self.assignee):
            return None
        value = self.assignee.strip()
        if value.lower() != "me":
            return value.lower()
        if self._viewer_login is None:
            data = await self._query(QUERY_VIEWER, {})
            viewer = data.get("viewer") or {}
            if not present_string(viewer.get("login")):
                raise TrackerError("tracker_response", "github viewer identity missing")
            self._viewer_login = viewer["login"]
        return self._viewer_login.lower()

    # ------------------------------------------------------------------ reads

    async def fetch_issues_by_states(self, state_names: list[str]) -> list[Issue]:
        wanted = {normalize_state(s) for s in state_names}
        if not wanted:
            return []
        meta = await self._project()
        # Closed issues only ever normalize to terminal states, so active-only polls skip them server-side.
        item_filter = "is:issue" if wanted & self._terminal else "is:issue is:open"
        nodes: list[Any] = []
        cursor: str | None = None
        while True:
            data = await self._query(
                query_items(bool(self.priority_field)),
                {
                    "project": meta.id,
                    **self._field_vars(),
                    "first": PAGE_SIZE,
                    "after": cursor,
                    "query": item_filter,
                },
            )
            connection = (data.get("node") or {}).get("items") if isinstance(data.get("node"), dict) else None
            if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
                raise TrackerError("tracker_response", "github project items payload has unexpected shape")
            nodes.extend(connection["nodes"])
            page = connection.get("pageInfo") or {}
            if page.get("hasNextPage") is True:
                cursor = page.get("endCursor")
                if not present_string(cursor):
                    raise TrackerError("tracker_pagination", "github hasNextPage without endCursor")
                continue
            break
        issues, malformed = await self._build(nodes, meta)
        if malformed:
            log.warning(kv(action="drop_malformed_issues", outcome="skipped", count=malformed))
        seen: set[str] = set()
        out = []
        for issue in issues:
            if normalize_state(issue.state) in wanted and issue.id not in seen:
                seen.add(issue.id)
                out.append(issue)
        return out

    async def fetch_issues_by_ids(self, issue_ids: list[str]) -> list[Issue]:
        ids = list(dict.fromkeys(issue_ids))
        if not ids:
            return []
        meta = await self._project()
        nodes: list[Any] = []
        for start in range(0, len(ids), PAGE_SIZE):
            data = await self._query(
                query_items_by_id(bool(self.priority_field)),
                {"ids": ids[start : start + PAGE_SIZE], **self._field_vars()},
                allow_not_found=True,
            )
            if not isinstance(data.get("nodes"), list):
                raise TrackerError("tracker_response", "github nodes payload has unexpected shape")
            nodes.extend(n for n in data["nodes"] if n is not None)
        issues, malformed = await self._build(nodes, meta)
        if malformed:
            raise TrackerError("tracker_response", "github returned a malformed requested issue")
        found = {issue.id: issue for issue in issues}
        return [found[i] for i in ids if i in found]

    # ------------------------------------------------------------------ normalization

    def _in_scope(self, node: dict[str, Any], meta: ProjectMeta) -> bool:
        """Issues of this project (and repo filter) only; drafts, PRs and archived items are out of scope."""
        if node.get("isArchived") is True:
            return False
        project = node.get("project")
        if isinstance(project, dict) and project.get("id") not in (None, meta.id):
            return False
        content = node.get("content")
        if not isinstance(content, dict) or content.get("__typename") != "Issue":
            return False
        if self.repo is not None or self.allowed_owners is not None:
            repo = content.get("repository")
            name = repo.get("nameWithOwner") if isinstance(repo, dict) else None
            if not isinstance(name, str) or not self._repo_allowed(name):
                return False
        return True

    def _repo_allowed(self, name_with_owner: str) -> bool:
        name = name_with_owner.lower()
        if self.repo is not None and name != self.repo:
            return False
        if self.allowed_owners is not None and name.split("/", 1)[0] not in self.allowed_owners:
            return False
        return True

    async def _build(self, nodes: list[Any], meta: ProjectMeta) -> tuple[list[Issue], int]:
        assignee = await self._assignee_match()
        scoped: list[dict[str, Any]] = []
        malformed = 0
        for node in nodes:
            if not isinstance(node, dict):
                malformed += 1
                continue
            if node.get("__typename") not in (None, "ProjectV2Item"):
                continue
            if self._in_scope(node, meta):
                scoped.append(node)
        # Live board state of every issue in this batch, so blockers on the same board reflect it.
        known: dict[str, str] = {}
        for node in scoped:
            content = node["content"]
            if present_string(content.get("id")):
                known[content["id"]] = self._issue_state(content.get("state"), content.get("stateReason"), _status(node))
        await self._resolve_blockers(scoped, known, meta)
        issues = []
        for node in scoped:
            issue = self.normalize(node, meta, known, assignee)
            if issue is None:
                malformed += 1
            else:
                issues.append(issue)
        return issues, malformed

    async def _resolve_blockers(self, nodes: list[dict[str, Any]], known: dict[str, str], meta: ProjectMeta) -> None:
        """Look up the board status of open blockers (of Todo issues) and open sub-issues not in this batch."""
        missing: list[str] = []
        for node in nodes:
            content = node["content"]
            for child in _sub_issue_nodes(content):  # open sub-issues: is the card already Done?
                child_id = child.get("id")
                if (present_string(child_id) and child_id not in known and child_id not in missing
                        and str(child.get("state")).upper() == "OPEN"):
                    missing.append(child_id)
            state = self._issue_state(content.get("state"), content.get("stateReason"), _status(node))
            if normalize_state(state) != "todo":
                continue
            for blocker in _blocker_nodes(content):
                blocker_id = blocker.get("id")
                if (
                    present_string(blocker_id)
                    and blocker_id not in known
                    and str(blocker.get("state")).upper() == "OPEN"
                    and blocker_id not in missing
                ):
                    missing.append(blocker_id)
        for start in range(0, len(missing), PAGE_SIZE):
            data = await self._query(
                QUERY_BLOCKERS, {"ids": missing[start : start + PAGE_SIZE], "status": self.status_field},
                allow_not_found=True,
            )
            for blocker in data.get("nodes") or []:
                if not isinstance(blocker, dict) or not present_string(blocker.get("id")):
                    continue
                status = None
                items = (blocker.get("projectItems") or {}).get("nodes") or []
                for item in items:
                    if isinstance(item, dict) and (item.get("project") or {}).get("id") == meta.id:
                        status = _status(item)
                        break
                known[blocker["id"]] = self._issue_state(
                    blocker.get("state"), blocker.get("stateReason"), status, open_default=OPEN_BLOCKER_STATE
                )

    def _issue_state(self, issue_state: Any, reason: Any, status: str | None, *, open_default: str = NO_STATUS) -> str:
        if str(issue_state).upper() == "CLOSED":
            if status and normalize_state(status) in self._terminal:
                return status
            return self._closed_state(reason)
        return status or open_default

    def _closed_state(self, reason: Any) -> str:
        cancelled = isinstance(reason, str) and reason.upper() in ("NOT_PLANNED", "DUPLICATE")
        candidates = ("Cancelled", "Canceled", "Duplicate", "Closed", "Done") if cancelled else ("Done", "Closed")
        for candidate in candidates:
            spelling = self._terminal_spelling.get(normalize_state(candidate))
            if spelling:
                return spelling
        return self.config.terminal_states[0] if self.config.terminal_states else "Closed"

    def normalize(
        self,
        node: dict[str, Any],
        meta: ProjectMeta,
        known: dict[str, str] | None = None,
        assignee_match: str | None = None,
    ) -> Issue | None:
        known = known or {}
        content = node.get("content") if isinstance(node.get("content"), dict) else {}
        repo = content.get("repository") if isinstance(content.get("repository"), dict) else {}
        number = content.get("number")
        if (
            not present_string(node.get("id"))
            or not present_string(content.get("id"))
            or not isinstance(number, int)
            or isinstance(number, bool)
            or not present_string(content.get("title"))
            or not present_string(repo.get("name"))
        ):
            return None
        state = self._issue_state(content.get("state"), content.get("stateReason"), _status(node))
        blockers = []
        for blocker in _blocker_nodes(content):
            blocker_repo = blocker.get("repository") if isinstance(blocker.get("repository"), dict) else {}
            blocker_number = blocker.get("number")
            identifier = (
                f"{blocker_repo['name']}-{blocker_number}"
                if present_string(blocker_repo.get("name")) and isinstance(blocker_number, int)
                else None
            )
            blocker_id = blocker.get("id") if isinstance(blocker.get("id"), str) else None
            blocker_state = known.get(blocker_id or "")
            if blocker_state is None:
                blocker_state = (
                    self._closed_state(blocker.get("stateReason"))
                    if str(blocker.get("state")).upper() == "CLOSED"
                    else None
                )
            blockers.append(BlockerRef(id=blocker_id, identifier=identifier, state=blocker_state))
        sub_issues = []
        for child in _sub_issue_nodes(content):
            child_repo = child.get("repository") if isinstance(child.get("repository"), dict) else {}
            child_id = child.get("id") if isinstance(child.get("id"), str) else None
            child_state = known.get(child_id or "")
            if child_state is None:
                child_state = (
                    self._closed_state(child.get("stateReason"))
                    if str(child.get("state")).upper() == "CLOSED"
                    else OPEN_BLOCKER_STATE
                )
            sub_issues.append(BlockerRef(
                id=child_id,
                identifier=(f"{child_repo['name']}-{child['number']}"
                            if present_string(child_repo.get("name")) and isinstance(child.get("number"), int) else None),
                state=child_state,
                title=child.get("title") if isinstance(child.get("title"), str) else None,
            ))
        parent = content.get("parent") if isinstance(content.get("parent"), dict) else {}
        parent_repo = parent.get("repository") if isinstance(parent.get("repository"), dict) else {}
        parent_identifier = (
            f"{parent_repo['name']}-{parent['number']}"
            if present_string(parent_repo.get("name")) and isinstance(parent.get("number"), int) else None
        )
        logins = [
            a["login"]
            for a in ((content.get("assignees") or {}).get("nodes") or [])
            if isinstance(a, dict) and present_string(a.get("login"))
        ]
        labels = [
            label.get("name")
            for label in ((content.get("labels") or {}).get("nodes") or [])
            if isinstance(label, dict)
        ]
        assigned = assignee_match is None or assignee_match in {login.lower() for login in logins}
        blocked = normalize_state(state) == "todo" and any(
            b.state is None or normalize_state(b.state) not in self._terminal for b in blockers
        )
        body = content.get("body")
        return Issue(
            id=node["id"],
            identifier=f"{repo['name']}-{number}",
            title=content["title"],
            state=state,
            dispatchable=assigned and not blocked,
            description=body if isinstance(body, str) and body.strip() else None,
            priority=self._priority(node.get("priority"), meta),
            branch_name=None,
            url=content.get("url") if isinstance(content.get("url"), str) else None,
            assignee_id=logins[0] if logins else None,
            labels=normalize_labels(labels),
            blocked_by=blockers,
            sub_issues=sub_issues,
            parent_identifier=parent_identifier,
            native_ref={
                "repo": repo.get("nameWithOwner"),
                "number": number,
                "issue_id": content["id"],
                "issue_state": str(content.get("state") or "").upper() or None,
                "project_item_id": node["id"],
                "project_url": meta.url,
                # Teamwork, for hooks (SYMPHONY_ISSUE_REF_*): space-separated identifiers.
                "parent_identifier": parent_identifier,
                "parent_number": parent.get("number") if isinstance(parent.get("number"), int) else None,
                "parent_title": parent.get("title") if isinstance(parent.get("title"), str) else None,
                "blocker_identifiers": " ".join(b.identifier for b in blockers if b.identifier) or None,
                "sub_issue_identifiers": " ".join(c.identifier for c in sub_issues if c.identifier) or None,
            },
            created_at=parse_rfc3339(content.get("createdAt")),
            updated_at=parse_rfc3339(content.get("updatedAt")),
        )

    @staticmethod
    def _priority(value: Any, meta: ProjectMeta) -> int | None:
        if not isinstance(value, dict):
            return None
        if "number" in value:
            return parse_priority(value.get("number"))
        option = value.get("optionId")
        if option in meta.priority_option_ids:
            return meta.priority_option_ids.index(option) + 1  # first option = highest priority
        return None

    # ------------------------------------------------------------------ housekeeping

    async def sync(self) -> None:
        """Per poll: accept repo invitations, put assigned issues on the board, and fix stale columns."""
        self._sync_count += 1
        problems = []
        steps = []
        if self.accept_invitations and self._sync_count % INVITATION_EVERY == 1:
            steps.append(self._accept_invitations)
        if self.auto_add:
            steps.append(self._add_assigned_issues)
        if self.sync_columns:
            steps.append(self._sync_closed_columns)
        for step in steps:
            try:
                await step()
            except TrackerError as exc:
                problems.append(f"{step.__name__}: {exc.message}")
        if problems:
            raise TrackerError("tracker_sync", "; ".join(problems))

    async def mark_started(self, issue: Issue) -> Issue:
        """Move a card from the first active column (Todo) to the next one (In Progress) when work starts."""
        active = list(self.config.active_states)
        if len(active) < 2 or normalize_state(issue.state) != normalize_state(active[0]):
            return issue
        result = await self._tool_update({"state": active[1]}, issue)
        if not result.success:
            raise TrackerError("tracker_response", result.text()[:200])
        log.info(kv(action="card_moved", outcome=active[1], reason="agent started", issue_identifier=issue.identifier))
        return replace(issue, state=active[1])

    async def _accept_invitations(self) -> None:
        status, body = await asyncio.to_thread(self._rest_transport, "GET", "/user/repository_invitations?per_page=100", None)
        if status != 200:
            raise TrackerError("tracker_status", f"listing invitations failed: HTTP {status}")
        try:
            invitations = json.loads(body)
        except ValueError as exc:
            raise TrackerError("tracker_response", "invitations payload is not JSON") from exc
        for invitation in invitations if isinstance(invitations, list) else []:
            repo = (invitation.get("repository") or {}).get("full_name") or ""
            owner = repo.split("/", 1)[0].lower()
            if not repo or self.allowed_owners is None or owner not in self.allowed_owners:
                continue  # never accept from owners outside the allowlist
            code, _ = await asyncio.to_thread(self._rest_transport, "PATCH",
                                              f"/user/repository_invitations/{invitation.get('id')}", None)
            log.info(kv(action="invitation", outcome="accepted" if code in (200, 204) else f"failed_{code}", repo=repo))

    async def _add_assigned_issues(self) -> None:
        login = await self._assignee_login()
        if not login:
            return
        meta = await self._project()
        todo = meta.status_options.get(normalize_state(self.config.active_states[0])) if self.config.active_states else None
        search = f"is:issue is:open archived:false assignee:{login}"
        if self.repo:
            search += f" repo:{self.repo}"
        elif self.allowed_owners:
            search += "".join(f" user:{o}" for o in sorted(self.allowed_owners))
        cursor = None
        for _ in range(10):  # at most 500 assigned issues
            data = await self._query(QUERY_ASSIGNED, {"search": search, "status": self.status_field,
                                                      "first": PAGE_SIZE, "after": cursor})
            result = data.get("search") or {}
            for node in result.get("nodes") or []:
                if not isinstance(node, dict) or not present_string(node.get("id")):
                    continue
                name = (node.get("repository") or {}).get("nameWithOwner") or ""
                if not self._repo_allowed(name):
                    continue
                ours = [i for i in (node.get("projectItems") or {}).get("nodes") or []
                        if isinstance(i, dict) and (i.get("project") or {}).get("id") == meta.id]
                if ours and _status(ours[0]):
                    continue  # already on the board with a column
                item_id = ours[0].get("id") if ours else None
                if not item_id:
                    added = await self._query(MUTATION_ADD_ITEM, {"project": meta.id, "content": node["id"]})
                    item_id = ((added.get("addProjectV2ItemById") or {}).get("item") or {}).get("id")
                if present_string(item_id) and todo is not None:
                    await self._query(MUTATION_STATUS, {"project": meta.id, "item": item_id,
                                                        "field": meta.status_field_id, "option": todo[0]})
                log.info(kv(action="card_added", outcome=todo[1] if todo else "no status",
                            issue_identifier=f"{name.split('/')[-1]}-{node.get('number')}"))
            page = result.get("pageInfo") or {}
            if page.get("hasNextPage") is not True or not present_string(page.get("endCursor")):
                break
            cursor = page["endCursor"]

    async def _sync_closed_columns(self) -> None:
        """A closed issue whose card is not in a terminal column (e.g. a board automation moved it back
        to In Progress when the pull request was linked) is moved to Done, or Cancelled if not planned."""
        meta = await self._project()
        cursor = None
        for _ in range(20):
            data = await self._query(query_items(bool(self.priority_field)), {
                "project": meta.id, **self._field_vars(), "first": PAGE_SIZE, "after": cursor,
                "query": "is:issue is:closed",
            })
            connection = (data.get("node") or {}).get("items") or {}
            for node in connection.get("nodes") or []:
                if not isinstance(node, dict) or not self._in_scope(node, meta):
                    continue
                column = _status(node)
                if column and normalize_state(column) in self._terminal:
                    continue
                target = meta.status_options.get(normalize_state(self._closed_state(node["content"].get("stateReason"))))
                if target is None:
                    continue
                await self._query(MUTATION_STATUS, {"project": meta.id, "item": node["id"],
                                                    "field": meta.status_field_id, "option": target[0]})
                content = node["content"]
                log.info(kv(action="card_moved", outcome=target[1], reason=f"issue closed (was {column or 'no status'})",
                            issue_identifier=f"{(content.get('repository') or {}).get('name')}-{content.get('number')}"))
            page = connection.get("pageInfo") or {}
            if page.get("hasNextPage") is not True or not present_string(page.get("endCursor")):
                break
            cursor = page["endCursor"]

    async def _assignee_login(self) -> str | None:
        if not present_string(self.assignee):
            return None
        value = self.assignee.strip()
        if value.lower() != "me":
            return value
        await self._assignee_match()
        return self._viewer_login

    def _rest_base(self) -> str:
        return self.endpoint[: -len("/graphql")] if self.endpoint.endswith("/graphql") else "https://api.github.com"

    def _urllib_rest(self, method: str, path: str, payload: Any) -> tuple[int, str]:
        request = urllib.request.Request(
            self._rest_base() + path, method=method,
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
                     "User-Agent": "symphony", "X-GitHub-Api-Version": "2022-11-28"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace") if exc.fp else ""
        except OSError as exc:
            raise TrackerError("tracker_request", f"github request failed: {exc}") from exc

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
            if name == TOOL_GET:
                return await self._tool_get(issue)
            if name == TOOL_SUBTASKS:
                return await self._tool_subtasks(arguments, issue)
            return await self._tool_update(arguments, issue)
        except TrackerError as exc:
            return ToolResult(False, {"error": {"category": exc.category, "message": exc.message}})

    async def _current(self, issue: Issue) -> Issue | None:
        found = await self.fetch_issues_by_ids([issue.id])
        return found[0] if found else None

    async def _tool_get(self, issue: Issue) -> ToolResult:
        current = await self._current(issue)
        if current is None:
            return ToolResult(False, {"error": {"message": f"issue {issue.identifier} is no longer on the board"}})
        data = await self._query(
            QUERY_ISSUE_DETAIL, {"id": current.native_ref["issue_id"], "comments": COMMENTS_SHOWN}
        )
        detail = data.get("node") if isinstance(data.get("node"), dict) else {}
        comments = detail.get("comments") or {}
        meta = await self._project()
        return ToolResult(
            True,
            {
                "identifier": current.identifier,
                "repo": current.native_ref.get("repo"),
                "number": current.native_ref.get("number"),
                "url": current.url,
                "state": current.state,
                "title": detail.get("title", current.title),
                "body": detail.get("body"),
                "issue_state": detail.get("state"),
                "labels": [n.get("name") for n in (detail.get("labels") or {}).get("nodes") or [] if isinstance(n, dict)],
                "assignees": [n.get("login") for n in (detail.get("assignees") or {}).get("nodes") or [] if isinstance(n, dict)],
                "blocked_by": [b.to_dict() for b in current.blocked_by],
                "sub_issues": [b.to_dict() for b in current.sub_issues],
                "parent": current.parent_identifier,
                "comments_total": comments.get("totalCount"),
                "comments": [
                    {
                        "author": (c.get("author") or {}).get("login"),
                        "at": c.get("createdAt"),
                        "body": c.get("body"),
                    }
                    for c in comments.get("nodes") or []
                    if isinstance(c, dict)
                ],
                "allowed_states": [display for _, display in meta.status_options.values()],
            },
        )

    async def _tool_update(self, arguments: dict[str, Any], issue: Issue) -> ToolResult:
        state = arguments.get("state")
        comment = arguments.get("comment")
        if state is None and comment is None:
            return ToolResult(False, {"error": {"message": "provide `state` and/or `comment`"}})
        if state is not None and not present_string(state):
            return ToolResult(False, {"error": {"message": "`state` must be a non-empty string"}})
        if comment is not None and not present_string(comment):
            return ToolResult(False, {"error": {"message": "`comment` must be a non-empty string"}})
        current = await self._current(issue)
        if current is None:
            return ToolResult(False, {"error": {"message": f"issue {issue.identifier} is no longer on the board"}})
        option = None
        if state is not None:
            meta = await self._project()
            option = meta.status_options.get(normalize_state(state))
            if option is None:  # the board may have gained a column since startup
                meta = await self._project(refresh=True)
                option = meta.status_options.get(normalize_state(state))
            if option is None:
                return ToolResult(
                    False,
                    {
                        "error": {
                            "message": f"unknown board status {state.strip()!r}",
                            "allowed_states": [display for _, display in meta.status_options.values()],
                        }
                    },
                )
        issue_id = current.native_ref["issue_id"]
        result: dict[str, Any] = {"ok": True, "issue": {"identifier": current.identifier, "url": current.url}}
        if comment is not None:
            data = await self._query(MUTATION_COMMENT, {"subject": issue_id, "body": comment})
            edge = ((data.get("addComment") or {}).get("commentEdge") or {}).get("node") or {}
            result["comment_url"] = edge.get("url")
        if option is not None:
            meta = await self._project()
            await self._query(
                MUTATION_STATUS,
                {"project": meta.id, "item": current.id, "field": meta.status_field_id, "option": option[0]},
            )
            closed = current.native_ref.get("issue_state") == "CLOSED"
            if self.close_on_terminal and not closed and normalize_state(option[1]) in self._terminal:
                reason = "NOT_PLANNED" if normalize_state(option[1]) in CANCEL_STATES else "COMPLETED"
                await self._query(MUTATION_CLOSE, {"id": issue_id, "reason": reason})
                result["issue"]["closed"] = True
            elif closed and normalize_state(option[1]) not in self._terminal:
                await self._query(MUTATION_REOPEN, {"id": issue_id})
                result["issue"]["reopened"] = True
            result["issue"]["state"] = option[1]
        else:
            result["issue"]["state"] = current.state
        return ToolResult(True, result)

    async def _tool_subtasks(self, arguments: dict[str, Any], issue: Issue) -> ToolResult:
        plan, problem = validate_subtasks(arguments.get("subtasks"))
        if problem:
            return ToolResult(False, {"error": {"message": problem}})
        current = await self._current(issue)
        if current is None:
            return ToolResult(False, {"error": {"message": f"issue {issue.identifier} is no longer on the board"}})
        data = await self._query(QUERY_SUBTASK_CONTEXT, {"id": current.native_ref["issue_id"]})
        node = data.get("node") if isinstance(data.get("node"), dict) else {}
        if node.get("parent"):
            return ToolResult(False, {"error": {"message": "this issue is already a subtask; subtasks are not split again. Implement it."}})
        existing = ((node.get("subIssues") or {}).get("totalCount")) or 0
        if existing:
            return ToolResult(False, {"error": {
                "message": f"this issue already has {existing} subtasks; it is not split twice",
                "sub_issues": [b.to_dict() for b in current.sub_issues]}})
        repo = node.get("repository") if isinstance(node.get("repository"), dict) else {}
        repo_labels = {
            normalize_state(l.get("name")): l.get("id")
            for l in (repo.get("labels") or {}).get("nodes") or []
            if isinstance(l, dict) and present_string(l.get("name")) and present_string(l.get("id"))
        }
        missing = [l for l in self.config.required_labels if normalize_state(l) not in repo_labels]
        if missing:
            return ToolResult(False, {"error": {"message": f"repository has no label(s) {missing}; create them first"}})
        meta = await self._project()
        todo_name = self.config.active_states[0] if self.config.active_states else "Todo"
        todo = meta.status_options.get(normalize_state(todo_name))
        if todo is None:
            return ToolResult(False, {"error": {"message": f"board has no {todo_name!r} column"}})
        assignees = await self._assignee_ids()
        created: dict[str, dict[str, Any]] = {}
        try:
            for task in plan:
                label_ids = [repo_labels[normalize_state(l)] for l in self.config.required_labels]
                for extra in task["labels"]:
                    label_id = repo_labels.get(normalize_state(extra))
                    if label_id and label_id not in label_ids:
                        label_ids.append(label_id)
                body = (f"Subtask of #{current.native_ref['number']} ({current.title}), "
                        f"planned by Symphony's lead agent.\n\n{task['body']}")
                made = await self._query(MUTATION_CREATE_ISSUE, {
                    "repo": repo["id"], "title": task["title"], "body": body, "labels": label_ids,
                    "parent": current.native_ref["issue_id"], "assignees": assignees or None,
                })
                new_issue = (made.get("createIssue") or {}).get("issue") or {}
                if not present_string(new_issue.get("id")):
                    raise TrackerError("tracker_response", f"github did not return the created issue for {task['key']!r}")
                created[task["key"]] = {"key": task["key"], "number": new_issue.get("number"),
                                        "url": new_issue.get("url"), "id": new_issue["id"], "title": task["title"]}
                item = await self._query(MUTATION_ADD_ITEM, {"project": meta.id, "content": new_issue["id"]})
                item_id = ((item.get("addProjectV2ItemById") or {}).get("item") or {}).get("id")
                if present_string(item_id):
                    await self._query(MUTATION_STATUS, {"project": meta.id, "item": item_id,
                                                        "field": meta.status_field_id, "option": todo[0]})
            for task in plan:
                for dep in task["depends_on"]:
                    await self._query(MUTATION_BLOCKED_BY, {"issue": created[task["key"]]["id"],
                                                            "blocker": created[dep]["id"]})
        except TrackerError as exc:
            return ToolResult(False, {"error": {
                "category": exc.category, "message": f"stopped part way: {exc.message}",
                "created": [{k: v for k, v in c.items() if k != "id"} for c in created.values()]}})
        listing = "\n".join(
            f"- [ ] #{created[t['key']]['number']} {t['title']}"
            + (f" (after {', '.join('#' + str(created[d]['number']) for d in t['depends_on'])})" if t["depends_on"] else "")
            for t in plan
        )
        try:
            await self._query(MUTATION_COMMENT, {"subject": current.native_ref["issue_id"], "body": (
                f"Symphony split this issue into {len(plan)} subtasks for parallel agents:\n\n{listing}\n\n"
                "The lead agent returns to integrate them when they are all finished.")})
        except TrackerError:
            pass  # the subtasks exist; the comment is a courtesy
        return ToolResult(True, {
            "ok": True,
            "subtasks": [{k: v for k, v in created[t["key"]].items() if k != "id"}
                         | {"depends_on": t["depends_on"]} for t in plan],
            "next": "End your turn now. Other agents pick up the subtasks; you are brought back to integrate.",
        })

    async def _assignee_ids(self) -> list[str]:
        if not present_string(self.assignee):
            return []
        value = self.assignee.strip()
        if value.lower() == "me":
            data = await self._query(QUERY_VIEWER_ID, {})
            viewer_id = (data.get("viewer") or {}).get("id")
            return [viewer_id] if present_string(viewer_id) else []
        data = await self._query(QUERY_USER_ID, {"login": value}, allow_not_found=True)
        user_id = (data.get("user") or {}).get("id")
        return [user_id] if present_string(user_id) else []


# ---------------------------------------------------------------- helpers


def _status(node: dict[str, Any]) -> str | None:
    value = node.get("status")
    name = value.get("name") if isinstance(value, dict) else None
    return name if present_string(name) else None


def _blocker_nodes(content: dict[str, Any]) -> list[dict[str, Any]]:
    blocked_by = content.get("blockedBy")
    nodes = blocked_by.get("nodes") if isinstance(blocked_by, dict) else None
    return [n for n in nodes or [] if isinstance(n, dict)]


def _sub_issue_nodes(content: dict[str, Any]) -> list[dict[str, Any]]:
    sub_issues = content.get("subIssues")
    nodes = sub_issues.get("nodes") if isinstance(sub_issues, dict) else None
    return [n for n in nodes or [] if isinstance(n, dict)]


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None
