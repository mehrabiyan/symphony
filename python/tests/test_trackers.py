import json
import os
import tempfile
import unittest
from unittest import mock

from symphony.config import TrackerConfig
from symphony.trackers import LinearAdapter, TrackerError
from symphony.trackers.file import FileTrackerAdapter

from .helpers import make_issue, read_issues, write_issues


def linear_config(**provider):
    base = {"project_slug": "proj", "api_key": "lin_test"}
    base.update(provider)
    return TrackerConfig(kind="linear", provider=base, required_labels=(), active_states=("Todo", "In Progress"),
                         terminal_states=("Done", "Cancelled"), workflow_dir="/tmp")


def node(identifier, **overrides):
    data = {
        "id": f"lin-{identifier}", "identifier": identifier, "title": f"T {identifier}", "description": None,
        "priority": 2, "state": {"name": "Todo"}, "branchName": None, "url": f"https://linear.app/x/{identifier}",
        "assignee": {"id": "user-1"}, "labels": {"nodes": [{"name": " Bug "}, {"name": "bug"}, {"name": ""}]},
        "inverseRelations": {"nodes": []}, "createdAt": "2026-01-02T03:04:05.000Z", "updatedAt": "garbage",
    }
    data.update(overrides)
    return data


class ScriptedTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []

    def __call__(self, payload):
        self.payloads.append(payload)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, body = response
        return status, body if isinstance(body, str) else json.dumps(body)


def page(nodes, has_next=False, cursor=None):
    return 200, {"data": {"issues": {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}}}


class LinearAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_inputs_make_no_requests(self):
        transport = ScriptedTransport([])
        adapter = LinearAdapter(linear_config(), transport=transport)
        self.assertEqual(await adapter.fetch_issues_by_states([]), [])
        self.assertEqual(await adapter.fetch_issues_by_ids([]), [])
        self.assertEqual(transport.payloads, [])

    async def test_pagination_preserves_order_and_normalizes(self):
        transport = ScriptedTransport([page([node("A-1"), node("A-2")], True, "c1"), page([node("A-3")])])
        adapter = LinearAdapter(linear_config(), transport=transport)
        issues = await adapter.fetch_issues_by_states(["Todo"])
        self.assertEqual([i.identifier for i in issues], ["A-1", "A-2", "A-3"])
        self.assertEqual(transport.payloads[1]["variables"]["after"], "c1")
        self.assertEqual(transport.payloads[0]["variables"]["projectSlug"], "proj")
        issue = issues[0]
        self.assertEqual(issue.labels, ["bug"])
        self.assertEqual(issue.created_at.year, 2026)
        self.assertIsNone(issue.updated_at)  # unusable optional metadata -> null
        self.assertTrue(issue.dispatchable)

    async def test_malformed_records_dropped_on_state_reads_but_fail_id_refresh(self):
        bad = node("A-9", title="")
        adapter = LinearAdapter(linear_config(), transport=ScriptedTransport([page([node("A-1"), bad])]))
        with self.assertLogs("symphony.tracker.linear", "WARNING"):
            issues = await adapter.fetch_issues_by_states(["Todo"])
        self.assertEqual([i.identifier for i in issues], ["A-1"])
        adapter = LinearAdapter(linear_config(), transport=ScriptedTransport([(200, {"data": {"issues": {"nodes": [bad]}}})]))
        with self.assertRaises(TrackerError) as ctx:
            await adapter.fetch_issues_by_ids(["lin-A-9"])
        self.assertEqual(ctx.exception.category, "tracker_response")

    async def test_refresh_by_ids_returns_full_snapshots_once_each(self):
        transport = ScriptedTransport([(200, {"data": {"issues": {"nodes": [node("A-2", state={"name": "In Progress"}), node("A-1")]}}})])
        adapter = LinearAdapter(linear_config(), transport=transport)
        issues = await adapter.fetch_issues_by_ids(["lin-A-1", "lin-A-2", "lin-A-1", "lin-gone"])
        self.assertEqual([i.identifier for i in issues], ["A-1", "A-2"])
        self.assertEqual(issues[1].state, "In Progress")
        self.assertEqual(transport.payloads[0]["variables"]["ids"], ["lin-A-1", "lin-A-2", "lin-gone"])

    async def test_dispatchable_blockers_and_assignee(self):
        blocked = node("A-1", inverseRelations={"nodes": [{"type": "blocks", "issue": {"id": "b", "identifier": "B-1", "state": {"name": "In Progress"}}}]})
        unblocked = node("A-2", inverseRelations={"nodes": [{"type": "blocks", "issue": {"id": "b", "identifier": "B-2", "state": {"name": "Done"}}}]})
        other_user = node("A-3", assignee={"id": "user-2"})
        transport = ScriptedTransport([(200, {"data": {"viewer": {"id": "user-1"}}}), page([blocked, unblocked, other_user])])
        adapter = LinearAdapter(linear_config(assignee="me"), transport=transport)
        issues = {i.identifier: i for i in await adapter.fetch_issues_by_states(["Todo"])}
        self.assertFalse(issues["A-1"].dispatchable)
        self.assertEqual(issues["A-1"].blocked_by[0].identifier, "B-1")
        self.assertTrue(issues["A-2"].dispatchable)
        self.assertFalse(issues["A-3"].dispatchable)  # included, but not dispatchable

    async def test_error_mapping(self):
        cases = [
            ((429, "slow down"), "tracker_rate_limited"),
            ((500, "oops"), "tracker_status"),
            ((200, "<html>"), "tracker_response"),
            ((200, {"errors": [{"message": "bad"}]}), "tracker_response"),
            ((200, {"errors": [{"message": "x", "extensions": {"code": "RATELIMITED"}}]}), "tracker_rate_limited"),
            (page([node("A-1")], True, None), "tracker_pagination"),
            (OSError("connection refused"), "tracker_request"),
        ]
        for response, category in cases:
            with self.subTest(category=category):
                adapter = LinearAdapter(linear_config(), transport=ScriptedTransport([response]))
                with self.assertRaises(TrackerError) as ctx:
                    await adapter.fetch_issues_by_states(["Todo"])
                self.assertEqual(ctx.exception.category, category)

    async def test_tool_and_secret_names(self):
        transport = ScriptedTransport([(200, {"data": {"issueUpdate": {"success": True}}}), (200, {"errors": [{"message": "nope"}]})])
        with mock.patch.dict(os.environ, {"MY_KEY": "lin_x"}):
            adapter = LinearAdapter(linear_config(api_key="$MY_KEY"), transport=transport)
        self.assertEqual(set(adapter.secret_environment_names()), {"LINEAR_API_KEY", "MY_KEY"})
        self.assertEqual([s["name"] for s in adapter.agent_tool_specs()], ["linear_graphql"])
        ok = await adapter.execute_agent_tool("linear_graphql", {"query": "mutation { x }"}, make_issue())
        self.assertTrue(ok.success)
        failed = await adapter.execute_agent_tool("linear_graphql", {"query": "query { y }"}, make_issue())
        self.assertFalse(failed.success)
        invalid = await adapter.execute_agent_tool("linear_graphql", {"variables": {}}, make_issue())
        self.assertFalse(invalid.success)
        unsupported = await adapter.execute_agent_tool("other", {}, make_issue())
        self.assertFalse(unsupported.success)
        self.assertEqual(len(transport.payloads), 2)


class FileAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "issues.yaml")
        write_issues(self.path, [
            {"id": "1", "identifier": "F-1", "title": "one", "state": "Todo", "labels": ["UI"], "priority": 1},
            {"id": "2", "identifier": "F-2", "title": "two", "state": "In Progress",
             "blocked_by": [{"identifier": "F-1", "state": "Todo"}]},
            {"id": "3", "identifier": "F-3", "title": "", "state": "Todo"},
            {"id": "4", "identifier": "F-4", "title": "blocked", "state": "Todo", "blocked_by": [{"identifier": "F-1", "state": "Todo"}]},
        ])
        self.config = TrackerConfig(kind="file", provider={"path": "issues.yaml"}, required_labels=(),
                                    active_states=("Todo", "In Progress"), terminal_states=("Done",), workflow_dir=self.tmp.name)

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_reads_and_normalization(self):
        adapter = FileTrackerAdapter(self.config)
        with self.assertLogs("symphony.tracker.file", "WARNING"):
            issues = await adapter.fetch_issues_by_states(["todo", "IN PROGRESS"])
        by_id = {i.identifier: i for i in issues}
        self.assertEqual(sorted(by_id), ["F-1", "F-2", "F-4"])
        self.assertEqual(by_id["F-1"].labels, ["ui"])
        self.assertTrue(by_id["F-2"].dispatchable)  # blockers only gate Todo
        self.assertFalse(by_id["F-4"].dispatchable)
        with self.assertRaises(TrackerError):
            await adapter.fetch_issues_by_ids(["3"])
        self.assertEqual([i.identifier for i in await adapter.fetch_issues_by_ids(["2", "99"])], ["F-2"])
        # Blocker state is resolved live from the referenced record in the same file.
        issue = (await adapter.fetch_issues_by_ids(["1"]))[0]
        await adapter.execute_agent_tool("tracker_update_issue", {"state": "Done"}, issue)
        self.assertTrue((await adapter.fetch_issues_by_ids(["4"]))[0].dispatchable)

    async def test_update_tool_is_scoped_to_current_issue(self):
        adapter = FileTrackerAdapter(self.config)
        issue = (await adapter.fetch_issues_by_ids(["1"]))[0]
        result = await adapter.execute_agent_tool("tracker_update_issue", {"state": "Done", "comment": "shipped"}, issue)
        self.assertTrue(result.success, result.output)
        record = next(r for r in read_issues(self.path) if r["id"] == "1")
        self.assertEqual(record["state"], "Done")
        self.assertEqual(record["comments"][0]["body"], "shipped")
        bad = await adapter.execute_agent_tool("tracker_update_issue", {}, issue)
        self.assertFalse(bad.success)
        got = await adapter.execute_agent_tool("tracker_get_issue", {}, issue)
        self.assertTrue(got.success)
        self.assertFalse((await adapter.execute_agent_tool("rm_rf", {}, issue)).success)


if __name__ == "__main__":
    unittest.main()
