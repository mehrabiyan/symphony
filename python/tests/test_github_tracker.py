import json
import unittest
from unittest import mock

from symphony.config import ConfigError, TrackerConfig
from symphony.trackers import TrackerError, adapter_class
from symphony.trackers.github import GitHubAdapter

PROJECT_ID = "PVT_1"
OPTIONS = [("opt-todo", "Todo"), ("opt-prog", "In Progress"), ("opt-done", "Done"), ("opt-cancel", "Cancelled")]


def gh_config(**provider):
    base = {"project_owner": "acme", "project_number": 3, "token": "ghp_test"}
    base.update(provider)
    return TrackerConfig(kind="github", provider=base, required_labels=(), active_states=("Todo", "In Progress"),
                         terminal_states=("Done", "Cancelled"), workflow_dir="/tmp")


def project_response(priority=False):
    project = {
        "id": PROJECT_ID, "title": "Board", "url": "https://github.com/orgs/acme/projects/3",
        "statusField": {"__typename": "ProjectV2SingleSelectField", "id": "field-status", "name": "Status",
                        "options": [{"id": i, "name": n} for i, n in OPTIONS]},
    }
    if priority:
        project["priorityField"] = {"__typename": "ProjectV2SingleSelectField", "id": "field-prio", "name": "Priority",
                                    "options": [{"id": "p-urgent", "name": "Urgent"}, {"id": "p-high", "name": "High"},
                                                {"id": "p-low", "name": "Low"}]}
    return {"data": {"repositoryOwner": {"login": "acme", "projectV2": project}}}


def item(number, status="Todo", *, repo="webapp", state="OPEN", reason=None, kind="Issue", archived=False,
         labels=("agent",), assignees=(), blocked_by=(), project=PROJECT_ID, priority=None, item_id=None):
    content = {"__typename": kind}
    if kind == "Issue":
        content.update({
            "id": f"I_{repo}_{number}", "number": number, "title": f"Issue {number}", "body": f"Body {number}",
            "url": f"https://github.com/acme/{repo}/issues/{number}", "state": state, "stateReason": reason,
            "createdAt": "2026-12-01T10:00:00Z", "updatedAt": "2026-12-02T10:00:00Z",
            "repository": {"name": repo, "nameWithOwner": f"acme/{repo}"},
            "labels": {"nodes": [{"name": n} for n in labels]},
            "assignees": {"nodes": [{"login": n} for n in assignees]},
            "blockedBy": {"nodes": list(blocked_by)},
        })
    node = {"__typename": "ProjectV2Item", "id": item_id or f"PVTI_{repo}_{number}", "isArchived": archived,
            "project": {"id": project}, "status": {"name": status, "optionId": "x"} if status else None,
            "content": content}
    if priority is not None:
        node["priority"] = priority
    return node


def blocker(number, state="OPEN", reason=None, repo="webapp"):
    return {"id": f"I_{repo}_{number}", "number": number, "state": state, "stateReason": reason,
            "repository": {"name": repo}}


def items_page(nodes, has_next=False, cursor=None):
    return {"data": {"node": {"items": {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}}}}


class Router:
    """Fake transport: answers each GraphQL operation from its own queue and records every payload."""

    def __init__(self, **queues):
        self.queues = {name: list(responses) for name, responses in queues.items()}
        self.calls = []

    def op(self, payload):
        query = payload["query"]
        for name in ("SymphonyGitHubProject", "SymphonyGitHubItemsById", "SymphonyGitHubItems",
                     "SymphonyGitHubViewerId", "SymphonyGitHubViewer", "SymphonyGitHubUserId",
                     "SymphonyGitHubSubtaskContext", "SymphonyGitHubCreateIssue", "SymphonyGitHubAddItem",
                     "SymphonyGitHubBlockedBy", "SymphonyGitHubAssigned", "SymphonyGitHubBlockers", "SymphonyGitHubIssueDetail",
                     "SymphonyGitHubComment", "SymphonyGitHubMove", "SymphonyGitHubClose", "SymphonyGitHubReopen"):
            if name in query:
                return name.replace("SymphonyGitHub", "")
        raise AssertionError(f"unexpected query {query[:60]}")

    def __call__(self, payload):
        name = self.op(payload)
        self.calls.append((name, payload["variables"]))
        queue = self.queues.get(name)
        if not queue:
            raise AssertionError(f"no scripted response for {name}")
        response = queue.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, tuple):
            status, body = response
        else:
            status, body = 200, response
        return status, body if isinstance(body, str) else json.dumps(body)

    def names(self):
        return [name for name, _ in self.calls]

    def variables(self, name):
        return [variables for call, variables in self.calls if call == name]


class ConfigTests(unittest.TestCase):
    def test_registered(self):
        self.assertIs(adapter_class(" GitHub "), GitHubAdapter)

    def test_validation(self):
        GitHubAdapter.validate_config(gh_config())
        GitHubAdapter.validate_config(gh_config(project_number="7", repo="acme/webapp", close_on_terminal=False))
        cases = [
            ({"project_owner": " "}, "invalid_tracker_config"),
            ({"project_number": 0}, "invalid_tracker_config"),
            ({"project_number": "three"}, "invalid_tracker_config"),
            ({"project_number": True}, "invalid_tracker_config"),
            ({"repo": "just-a-name"}, "invalid_tracker_config"),
            ({"status_field": ""}, "invalid_tracker_config"),
            ({"close_on_terminal": "yes"}, "invalid_tracker_config"),
            ({"token": "$SYMPHONY_TEST_UNSET_TOKEN"}, "missing_tracker_secret"),
        ]
        for override, code in cases:
            with self.subTest(override=override):
                with self.assertRaises(ConfigError) as ctx:
                    GitHubAdapter.validate_config(gh_config(**override))
                self.assertEqual(ctx.exception.code, code)

    def test_token_fallback_and_secret_names(self):
        provider = {"project_owner": "acme", "project_number": 1}
        with mock.patch.dict("os.environ", {"GH_TOKEN": "from-gh"}, clear=True):
            self.assertEqual(GitHubAdapter.resolve_token(provider), "from-gh")
        with mock.patch.dict("os.environ", {"GITHUB_TOKEN": "a", "GH_TOKEN": "b"}, clear=True):
            self.assertEqual(GitHubAdapter.resolve_token(provider), "a")
        with mock.patch.dict("os.environ", {"MY_TOKEN": "mine"}, clear=True):
            config = gh_config(token="$MY_TOKEN")
            self.assertEqual(GitHubAdapter.resolve_token(config.provider), "mine")
            self.assertEqual(GitHubAdapter(config).secret_environment_names(), ["GITHUB_TOKEN", "GH_TOKEN", "MY_TOKEN"])


class ReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_inputs_make_no_requests(self):
        router = Router()
        adapter = GitHubAdapter(gh_config(), transport=router)
        self.assertEqual(await adapter.fetch_issues_by_states([]), [])
        self.assertEqual(await adapter.fetch_issues_by_ids([]), [])
        self.assertEqual(router.calls, [])

    async def test_poll_paginates_filters_and_normalizes(self):
        router = Router(
            Project=[project_response()],
            Items=[
                items_page([item(1), item(2, "In Progress"), item(3, "Backlog"), item(4, kind="DraftIssue")], True, "c1"),
                items_page([item(5, kind="PullRequest"), item(6, archived=True), item(7, project="PVT_other"),
                            item(8, None)]),
            ],
        )
        adapter = GitHubAdapter(gh_config(), transport=router)
        issues = await adapter.fetch_issues_by_states(["Todo", "In Progress"])
        self.assertEqual([i.identifier for i in issues], ["webapp-1", "webapp-2"])
        first = router.variables("Items")[0]
        self.assertEqual(first["query"], "is:issue is:open")
        self.assertEqual(first["project"], PROJECT_ID)
        self.assertEqual(first["status"], "Status")
        self.assertEqual(router.variables("Items")[1]["after"], "c1")
        issue = issues[0]
        self.assertEqual(issue.id, "PVTI_webapp_1")
        self.assertEqual(issue.title, "Issue 1")
        self.assertEqual(issue.description, "Body 1")
        self.assertEqual(issue.labels, ["agent"])
        self.assertEqual(issue.url, "https://github.com/acme/webapp/issues/1")
        self.assertEqual(issue.created_at.year, 2026)
        self.assertTrue(issue.dispatchable)
        self.assertEqual(issue.native_ref["repo"], "acme/webapp")
        self.assertEqual(issue.native_ref["number"], 1)
        self.assertEqual(issue.native_ref["issue_id"], "I_webapp_1")
        self.assertEqual(issue.native_ref["issue_state"], "OPEN")
        # project metadata is resolved once and cached
        self.assertEqual(router.names().count("Project"), 1)

    async def test_items_without_status_are_no_status(self):
        router = Router(Project=[project_response()], Items=[items_page([item(8, None)])])
        adapter = GitHubAdapter(gh_config(), transport=router)
        self.assertEqual(await adapter.fetch_issues_by_states(["Todo"]), [])

    async def test_repo_filter(self):
        router = Router(Project=[project_response()], Items=[items_page([item(1), item(2, repo="api")])])
        adapter = GitHubAdapter(gh_config(repo="ACME/api"), transport=router)
        self.assertEqual([i.identifier for i in await adapter.fetch_issues_by_states(["Todo"])], ["api-2"])

    async def test_closed_issues_map_to_terminal_states(self):
        router = Router(
            Project=[project_response()],
            Items=[items_page([
                item(1, "In Progress", state="CLOSED", reason="COMPLETED"),
                item(2, "Todo", state="CLOSED", reason="NOT_PLANNED"),
                item(3, "Cancelled", state="CLOSED", reason="COMPLETED"),
            ])],
        )
        adapter = GitHubAdapter(gh_config(), transport=router)
        issues = await adapter.fetch_issues_by_states(["Done", "Cancelled"])
        self.assertEqual({i.identifier: i.state for i in issues},
                         {"webapp-1": "Done", "webapp-2": "Cancelled", "webapp-3": "Cancelled"})
        self.assertEqual(router.variables("Items")[0]["query"], "is:issue")  # terminal poll includes closed

    async def test_blockers_use_live_board_state(self):
        router = Router(
            Project=[project_response()],
            Items=[items_page([
                item(1, blocked_by=[blocker(2)]),                       # blocker on board, In Progress
                item(2, "In Progress"),
                item(3, blocked_by=[blocker(9, "CLOSED", "COMPLETED")]),  # closed blocker -> not blocking
                item(4, blocked_by=[blocker(20)]),                      # open blocker not in batch -> lookup
                item(5, blocked_by=[blocker(21)]),                      # lookup says Done on this board
                item(6, "In Progress", blocked_by=[blocker(22)]),       # only Todo issues are gated
            ])],
            Blockers=[{"data": {"nodes": [
                {"id": "I_webapp_20", "state": "OPEN", "stateReason": None, "projectItems": {"nodes": []}},
                {"id": "I_webapp_21", "state": "OPEN", "stateReason": None,
                 "projectItems": {"nodes": [{"project": {"id": "PVT_other"}, "status": {"name": "Todo"}},
                                            {"project": {"id": PROJECT_ID}, "status": {"name": "Done"}}]}},
            ]}}],
        )
        adapter = GitHubAdapter(gh_config(), transport=router)
        issues = {i.identifier: i for i in await adapter.fetch_issues_by_states(["Todo", "In Progress"])}
        self.assertFalse(issues["webapp-1"].dispatchable)
        self.assertEqual(issues["webapp-1"].blocked_by[0].to_dict(),
                         {"id": "I_webapp_2", "identifier": "webapp-2", "state": "In Progress"})
        self.assertTrue(issues["webapp-3"].dispatchable)
        self.assertEqual(issues["webapp-3"].blocked_by[0].state, "Done")
        self.assertFalse(issues["webapp-4"].dispatchable)
        self.assertEqual(issues["webapp-4"].blocked_by[0].state, "Open")
        self.assertTrue(issues["webapp-5"].dispatchable)
        self.assertTrue(issues["webapp-6"].dispatchable)
        self.assertEqual(router.variables("Blockers")[0]["ids"], ["I_webapp_20", "I_webapp_21"])

    async def test_assignee_me_routes_by_viewer(self):
        router = Router(
            Project=[project_response()],
            Viewer=[{"data": {"viewer": {"login": "Bot-User"}}}],
            Items=[items_page([item(1, assignees=["bot-user"]), item(2, assignees=["someone"]), item(3)])],
        )
        adapter = GitHubAdapter(gh_config(assignee="me"), transport=router)
        issues = {i.identifier: i for i in await adapter.fetch_issues_by_states(["Todo"])}
        self.assertTrue(issues["webapp-1"].dispatchable)
        self.assertEqual(issues["webapp-1"].assignee_id, "bot-user")
        self.assertFalse(issues["webapp-2"].dispatchable)
        self.assertFalse(issues["webapp-3"].dispatchable)

    async def test_priority_field_option_order(self):
        router = Router(
            Project=[project_response(priority=True)],
            Items=[items_page([
                item(1, priority={"name": "Low", "optionId": "p-low"}),
                item(2, priority={"name": "Urgent", "optionId": "p-urgent"}),
                item(3, priority=None),
                item(4, priority={"number": 2}),
            ])],
        )
        adapter = GitHubAdapter(gh_config(priority_field="Priority"), transport=router)
        issues = {i.identifier: i.priority for i in await adapter.fetch_issues_by_states(["Todo"])}
        self.assertEqual(issues, {"webapp-1": 3, "webapp-2": 1, "webapp-3": None, "webapp-4": 2})
        self.assertEqual(router.variables("Items")[0]["priority"], "Priority")

    async def test_refresh_by_id_keeps_order_and_omits_missing(self):
        router = Router(
            Project=[project_response()],
            ItemsById=[{
                "data": {"nodes": [item(2, "Done", state="CLOSED", reason="COMPLETED"), None,
                                   item(1), item(7, project="PVT_other")]},
                "errors": [{"type": "NOT_FOUND", "message": "Could not resolve to a node"}],
            }],
        )
        adapter = GitHubAdapter(gh_config(), transport=router)
        issues = await adapter.fetch_issues_by_ids(["PVTI_webapp_1", "PVTI_gone", "PVTI_webapp_2", "PVTI_webapp_7"])
        self.assertEqual([(i.identifier, i.state) for i in issues], [("webapp-1", "Todo"), ("webapp-2", "Done")])

    async def test_malformed_dropped_on_poll_but_fail_refresh(self):
        bad = item(9)
        bad["content"]["title"] = ""
        router = Router(Project=[project_response()], Items=[items_page([item(1), bad])])
        adapter = GitHubAdapter(gh_config(), transport=router)
        with self.assertLogs("symphony.tracker.github", "WARNING"):
            issues = await adapter.fetch_issues_by_states(["Todo"])
        self.assertEqual([i.identifier for i in issues], ["webapp-1"])
        router = Router(Project=[project_response()], ItemsById=[{"data": {"nodes": [bad]}}])
        adapter = GitHubAdapter(gh_config(), transport=router)
        with self.assertRaises(TrackerError) as ctx:
            await adapter.fetch_issues_by_ids(["PVTI_webapp_9"])
        self.assertEqual(ctx.exception.category, "tracker_response")


class ErrorTests(unittest.IsolatedAsyncioTestCase):
    async def fetch_error(self, *responses):
        router = Router(Project=list(responses))
        adapter = GitHubAdapter(gh_config(), transport=router)
        with self.assertRaises(TrackerError) as ctx:
            await adapter.fetch_issues_by_states(["Todo"])
        return ctx.exception

    async def test_error_categories(self):
        self.assertEqual((await self.fetch_error((401, "Bad credentials"))).category, "tracker_status")
        self.assertEqual((await self.fetch_error((403, "API rate limit exceeded"))).category, "tracker_rate_limited")
        self.assertEqual((await self.fetch_error((429, ""))).category, "tracker_rate_limited")
        self.assertEqual((await self.fetch_error((200, "<html>"))).category, "tracker_response")
        self.assertEqual((await self.fetch_error(OSError("boom"))).category, "tracker_request")
        limited = {"errors": [{"type": "RATE_LIMITED", "message": "slow down"}]}
        self.assertEqual((await self.fetch_error(limited)).category, "tracker_rate_limited")
        scopes = await self.fetch_error({"errors": [{"type": "INSUFFICIENT_SCOPES", "message": "needs read:project"}]})
        self.assertEqual(scopes.category, "tracker_status")
        self.assertIn("gh auth refresh -s project", scopes.message)

    async def test_missing_project_and_status_field(self):
        missing = await self.fetch_error({"data": {"repositoryOwner": {"login": "acme", "projectV2": None}},
                                          "errors": [{"type": "NOT_FOUND", "message": "no project"}]})
        self.assertIn("project #3", missing.message)
        no_owner = await self.fetch_error({"data": {"repositoryOwner": None}})
        self.assertIn("owner 'acme'", no_owner.message)
        response = project_response()
        response["data"]["repositoryOwner"]["projectV2"]["statusField"] = None
        self.assertIn("single-select field named 'Status'", (await self.fetch_error(response)).message)

    async def test_pagination_without_cursor(self):
        router = Router(Project=[project_response()], Items=[items_page([item(1)], True, None)])
        adapter = GitHubAdapter(gh_config(), transport=router)
        with self.assertRaises(TrackerError) as ctx:
            await adapter.fetch_issues_by_states(["Todo"])
        self.assertEqual(ctx.exception.category, "tracker_pagination")


class ToolTests(unittest.IsolatedAsyncioTestCase):
    async def current(self, router, adapter, node):
        router.queues.setdefault("ItemsById", []).append({"data": {"nodes": [node]}})
        router.queues.setdefault("Project", []).append(project_response())
        issues = await adapter.fetch_issues_by_ids([node["id"]])
        router.queues["ItemsById"].append({"data": {"nodes": [node]}})  # the tool re-reads the issue
        return issues[0]

    async def test_tool_specs_match_file_tracker_names(self):
        adapter = GitHubAdapter(gh_config(), transport=Router())
        self.assertEqual([s["name"] for s in adapter.agent_tool_specs()], ["tracker_get_issue", "tracker_update_issue", "tracker_create_subtasks"])
        result = await adapter.execute_agent_tool("linear_graphql", {}, None)
        self.assertFalse(result.success)

    async def test_get_issue(self):
        router = Router(IssueDetail=[{"data": {"node": {
            "number": 1, "title": "Issue 1", "body": "Body 1", "url": "u", "state": "OPEN", "stateReason": None,
            "labels": {"nodes": [{"name": "agent"}]}, "assignees": {"nodes": [{"login": "bot"}]},
            "comments": {"totalCount": 1, "nodes": [{"author": {"login": "ali"}, "createdAt": "t", "body": "hi"}]},
        }}}])
        adapter = GitHubAdapter(gh_config(), transport=router)
        issue = await self.current(router, adapter, item(1))
        result = await adapter.execute_agent_tool("tracker_get_issue", {}, issue)
        self.assertTrue(result.success, result.output)
        self.assertEqual(result.output["state"], "Todo")
        self.assertEqual(result.output["comments"], [{"author": "ali", "at": "t", "body": "hi"}])
        self.assertEqual(result.output["allowed_states"], ["Todo", "In Progress", "Done", "Cancelled"])
        self.assertEqual(router.variables("IssueDetail")[0]["id"], "I_webapp_1")

    async def test_update_comment_then_move_to_done_closes_issue(self):
        router = Router(
            Comment=[{"data": {"addComment": {"commentEdge": {"node": {"url": "https://c"}}}}}],
            Move=[{"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI_webapp_1"}}}}],
            Close=[{"data": {"closeIssue": {"issue": {"state": "CLOSED"}}}}],
        )
        adapter = GitHubAdapter(gh_config(), transport=router)
        issue = await self.current(router, adapter, item(1, "In Progress"))
        result = await adapter.execute_agent_tool("tracker_update_issue", {"state": "done", "comment": "Shipped"}, issue)
        self.assertTrue(result.success, result.output)
        self.assertEqual(router.names()[-3:], ["Comment", "Move", "Close"])
        self.assertEqual(router.variables("Comment")[0], {"subject": "I_webapp_1", "body": "Shipped"})
        self.assertEqual(router.variables("Move")[0],
                         {"project": PROJECT_ID, "item": "PVTI_webapp_1", "field": "field-status", "option": "opt-done"})
        self.assertEqual(router.variables("Close")[0], {"id": "I_webapp_1", "reason": "COMPLETED"})
        self.assertEqual(result.output["issue"]["state"], "Done")
        self.assertEqual(result.output["comment_url"], "https://c")

    async def test_cancel_closes_as_not_planned_and_close_can_be_disabled(self):
        router = Router(Move=[{"data": {}}], Close=[{"data": {}}])
        adapter = GitHubAdapter(gh_config(), transport=router)
        issue = await self.current(router, adapter, item(1, "In Progress"))
        await adapter.execute_agent_tool("tracker_update_issue", {"state": "Cancelled"}, issue)
        self.assertEqual(router.variables("Close")[0]["reason"], "NOT_PLANNED")

        router = Router(Move=[{"data": {}}])
        adapter = GitHubAdapter(gh_config(close_on_terminal=False), transport=router)
        issue = await self.current(router, adapter, item(1, "In Progress"))
        result = await adapter.execute_agent_tool("tracker_update_issue", {"state": "Done"}, issue)
        self.assertTrue(result.success)
        self.assertNotIn("Close", router.names())

    async def test_moving_closed_issue_to_active_state_reopens(self):
        router = Router(Move=[{"data": {}}], Reopen=[{"data": {}}])
        adapter = GitHubAdapter(gh_config(), transport=router)
        issue = await self.current(router, adapter, item(1, "Done", state="CLOSED", reason="COMPLETED"))
        result = await adapter.execute_agent_tool("tracker_update_issue", {"state": "Todo"}, issue)
        self.assertTrue(result.success, result.output)
        self.assertTrue(result.output["issue"]["reopened"])
        self.assertEqual(router.variables("Reopen")[0], {"id": "I_webapp_1"})

    async def test_unknown_state_refreshes_board_then_fails_with_allowed_states(self):
        router = Router()
        adapter = GitHubAdapter(gh_config(), transport=router)
        issue = await self.current(router, adapter, item(1))
        router.queues["Project"].append(project_response())  # refresh after the miss
        result = await adapter.execute_agent_tool("tracker_update_issue", {"state": "Human Review"}, issue)
        self.assertFalse(result.success)
        self.assertEqual(result.output["error"]["allowed_states"], ["Todo", "In Progress", "Done", "Cancelled"])
        self.assertEqual(router.names().count("Project"), 2)
        self.assertNotIn("Move", router.names())

    async def test_argument_validation_and_errors_become_tool_failures(self):
        adapter = GitHubAdapter(gh_config(), transport=Router())
        for arguments in ({}, {"state": " "}, {"comment": ""}, "text"):
            with self.subTest(arguments=arguments):
                result = await adapter.execute_agent_tool("tracker_update_issue", arguments, None)
                self.assertFalse(result.success)
        router = Router(Comment=[{"errors": [{"type": "FORBIDDEN", "message": "nope"}]}])
        adapter = GitHubAdapter(gh_config(), transport=router)
        issue = await self.current(router, adapter, item(1))
        result = await adapter.execute_agent_tool("tracker_update_issue", {"comment": "hi"}, issue)
        self.assertFalse(result.success)
        self.assertEqual(result.output["error"]["category"], "tracker_response")

    async def test_issue_removed_from_board(self):
        router = Router()
        adapter = GitHubAdapter(gh_config(), transport=router)
        issue = await self.current(router, adapter, item(1))
        router.queues["ItemsById"] = [{"data": {"nodes": [None]}, "errors": [{"type": "NOT_FOUND", "message": "x"}]}]
        result = await adapter.execute_agent_tool("tracker_update_issue", {"comment": "hi"}, issue)
        self.assertFalse(result.success)
        self.assertIn("no longer on the board", result.output["error"]["message"])


if __name__ == "__main__":
    unittest.main()
