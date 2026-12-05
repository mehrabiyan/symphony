import asyncio
import json
import os
import tempfile
import time
import unittest

from symphony.config import ConfigError
from symphony.issue import BlockerRef
from symphony.orchestrator import Orchestrator, WorkflowStore
from symphony.sizing import SizingDecision
from symphony.teamwork import INTEGRATE, PLAN, SOLO, SUBTASK, children_pending, role_brief, role_for
from symphony.trackers.base import validate_subtasks
from symphony.trackers.file import FileTrackerAdapter
from symphony.trackers.github import GitHubAdapter

from .helpers import config_from, make_issue, read_issues, write_issues, write_workflow
from .test_acp import fake_acp_command
from .test_github_tracker import PROJECT_ID, Router, gh_config, item, project_response


def team_config(team=None, **acp):
    return config_from({
        "tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
        "agent": {"runtime": "acp"},
        "acp": {"team": team if team is not None else {"max_subtasks": 5}, **acp},
    })


def large():
    return SizingDecision("large", "big", "fake/big")


class ConfigTests(unittest.TestCase):
    def test_team_block(self):
        team = team_config().acp.team
        self.assertEqual((team.enabled, team.split_sizes, team.max_subtasks, team.split_label, team.branch_prefix),
                         (True, ("large",), 5, "split", "symphony/"))
        self.assertFalse(team_config(team={}).acp.team.enabled)
        self.assertFalse(team_config(team={"enabled": False, "max_subtasks": 3}).acp.team.enabled)
        self.assertEqual(team_config(team={"split_sizes": "Medium"}).acp.team.split_sizes, ("medium",))
        for bad in ({"split_sizes": ["huge"]}, {"max_subtasks": 1}, {"enabled": "yes"}, {"split_label": 3}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                team_config(team=bad)


class RoleTests(unittest.TestCase):
    def test_roles(self):
        config = team_config()
        plain = make_issue()
        self.assertEqual(role_for(plain, config, None), SOLO)
        self.assertEqual(role_for(plain, config, SizingDecision("medium", "", None)), SOLO)
        self.assertEqual(role_for(plain, config, large()), PLAN)
        self.assertEqual(role_for(make_issue(labels=["Split"]), config, None), PLAN)
        self.assertEqual(role_for(make_issue(labels=["no-split"]), config, large()), SOLO)  # explicit opt-out
        child = make_issue(parent_identifier="P-1")
        self.assertEqual(role_for(child, config, large()), SUBTASK)  # subtasks are never split again
        waiting = make_issue(sub_issues=[BlockerRef("a", "P-1.1", "Done"), BlockerRef("b", "P-1.2", "Todo")])
        self.assertTrue(children_pending(waiting, config))
        finished = make_issue(sub_issues=[BlockerRef("a", "P-1.1", "Done"), BlockerRef("b", "P-1.2", "Cancelled")])
        self.assertFalse(children_pending(finished, config))
        self.assertEqual(role_for(finished, config, large()), INTEGRATE)
        self.assertEqual(role_for(plain, team_config(team={}), large()), SOLO)  # team disabled

    def test_briefs(self):
        config = team_config()
        self.assertEqual(role_brief(SOLO, make_issue(), config), "")
        self.assertIn("tracker_create_subtasks", role_brief(PLAN, make_issue(), config))
        self.assertIn("2 to 5 subtasks", role_brief(PLAN, make_issue(), config))
        finished = make_issue(identifier="P-1", sub_issues=[BlockerRef("a", "P-1.1", "Done", "Base")])
        brief = role_brief(INTEGRATE, finished, config)
        self.assertIn("P-1.1: Base [Done] (branch `symphony/P-1.1`)", brief)
        self.assertIn("origin/symphony/P-1", brief)
        self.assertIn("subtask of P-9", role_brief(SUBTASK, make_issue(parent_identifier="P-9"), config))


class ValidateTests(unittest.TestCase):
    def test_validation(self):
        ok = [{"key": "a", "title": "A", "body": "x"}, {"key": "b", "title": "B", "body": "y", "depends_on": ["a", "a"]}]
        plan, problem = validate_subtasks(ok)
        self.assertIsNone(problem)
        self.assertEqual(plan[1]["depends_on"], ["a"])
        cases = {
            "list of 2": [ok[0]],
            "unique": [ok[0], dict(ok[0])],
            "unknown or itself": [ok[0], {"key": "b", "title": "B", "body": "y", "depends_on": ["zz"]}],
            "cycle": [{"key": "a", "title": "A", "body": "x", "depends_on": ["b"]},
                      {"key": "b", "title": "B", "body": "y", "depends_on": ["a"]}],
            "non-empty": [ok[0], {"key": "b", "title": " ", "body": "y"}],
        }
        for expected, raw in cases.items():
            with self.subTest(expected=expected):
                self.assertIn(expected, validate_subtasks(raw)[1])


class FileTrackerTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_subtasks_and_read_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "issues.yaml")
            write_issues(path, [{"id": "7", "identifier": "P-7", "title": "Big", "state": "In Progress"}])
            config = config_from({"tracker": {"kind": "file", "provider": {"path": path},
                                              "required_labels": ["agent"]}})
            adapter = FileTrackerAdapter(config.tracker)
            parent = (await adapter.fetch_issues_by_ids(["7"]))[0]
            plan = [{"key": "a", "title": "A", "body": "x", "labels": ["small"]},
                    {"key": "b", "title": "B", "body": "y", "depends_on": ["a"]}]
            result = await adapter.execute_agent_tool("tracker_create_subtasks", {"subtasks": plan}, parent)
            self.assertTrue(result.success, result.output)
            issues = {i.identifier: i for i in await adapter.fetch_issues_by_states(["Todo", "In Progress"])}
            self.assertEqual([c.identifier for c in issues["P-7"].sub_issues], ["P-7.1", "P-7.2"])
            self.assertEqual(issues["P-7.1"].parent_identifier, "P-7")
            self.assertEqual(issues["P-7.1"].labels, ["agent", "small"])
            self.assertTrue(issues["P-7.1"].dispatchable)
            self.assertFalse(issues["P-7.2"].dispatchable)  # waits for P-7.1
            again = await adapter.execute_agent_tool("tracker_create_subtasks", {"subtasks": plan}, issues["P-7"])
            self.assertIn("already has subtasks", again.output["error"]["message"])
            nested = await adapter.execute_agent_tool("tracker_create_subtasks", {"subtasks": plan}, issues["P-7.1"])
            self.assertIn("already a subtask", nested.output["error"]["message"])
            self.assertEqual(len(read_issues(path)), 3)


def child(number, state="OPEN", title=None, reason=None):
    return {"id": f"I_webapp_{number}", "number": number, "title": title or f"Child {number}", "state": state,
            "stateReason": reason, "repository": {"name": "webapp"}}


class GitHubTests(unittest.IsolatedAsyncioTestCase):
    async def test_parent_and_sub_issues_are_normalized(self):
        parent = item(1, "In Progress")
        parent["content"]["subIssues"] = {"nodes": [child(2, "CLOSED", reason="COMPLETED"), child(3)]}
        sub = item(3, "Todo")
        sub["content"]["parent"] = {"id": "I_webapp_1", "number": 1, "title": "Big one", "repository": {"name": "webapp"}}
        router = Router(Project=[project_response()], Items=[{"data": {"node": {"items": {
            "nodes": [parent, sub], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}])
        adapter = GitHubAdapter(gh_config(), transport=router)
        issues = {i.identifier: i for i in await adapter.fetch_issues_by_states(["Todo", "In Progress"])}
        self.assertEqual([(c.identifier, c.state, c.title) for c in issues["webapp-1"].sub_issues],
                         [("webapp-2", "Done", "Child 2"), ("webapp-3", "Todo", "Child 3")])  # live board state
        self.assertEqual(issues["webapp-1"].native_ref["sub_issue_identifiers"], "webapp-2 webapp-3")
        self.assertEqual(issues["webapp-3"].parent_identifier, "webapp-1")
        self.assertEqual((issues["webapp-3"].native_ref["parent_number"], issues["webapp-3"].native_ref["parent_title"]),
                         (1, "Big one"))
        self.assertNotIn("SubtaskContext", router.names())

    async def test_create_subtasks(self):
        node = item(1, "In Progress")
        router = Router(
            Project=[project_response()],
            ItemsById=[{"data": {"nodes": [node]}}],
            SubtaskContext=[{"data": {"node": {"id": "I_webapp_1", "number": 1, "title": "Issue 1", "parent": None,
                                               "subIssues": {"totalCount": 0},
                                               "repository": {"id": "R_1", "nameWithOwner": "acme/webapp",
                                                              "labels": {"nodes": [{"id": "L_agent", "name": "agent"},
                                                                                   {"id": "L_small", "name": "small"}]}}}}}],
            CreateIssue=[{"data": {"createIssue": {"issue": {"id": "I_new_10", "number": 10, "url": "u10"}}}},
                         {"data": {"createIssue": {"issue": {"id": "I_new_11", "number": 11, "url": "u11"}}}}],
            AddItem=[{"data": {"addProjectV2ItemById": {"item": {"id": "PVTI_10"}}}},
                     {"data": {"addProjectV2ItemById": {"item": {"id": "PVTI_11"}}}}],
            Move=[{"data": {}}, {"data": {}}],
            BlockedBy=[{"data": {"addBlockedBy": {"issue": {"id": "I_new_11"}}}}],
            Comment=[{"data": {"addComment": {"commentEdge": {"node": {"url": "c"}}}}}],
        )
        tracker = gh_config()
        tracker = type(tracker)(**{**tracker.__dict__, "required_labels": ("agent",)})
        adapter = GitHubAdapter(tracker, transport=router)
        issue = adapter.normalize(node, await adapter._project())
        plan = [{"key": "base", "title": "Base", "body": "Do base", "labels": ["small", "nope"]},
                {"key": "feat", "title": "Feature", "body": "Do feature", "depends_on": ["base"]}]
        result = await adapter.execute_agent_tool("tracker_create_subtasks", {"subtasks": plan}, issue)
        self.assertTrue(result.success, result.output)
        self.assertEqual([s["number"] for s in result.output["subtasks"]], [10, 11])
        created = router.variables("CreateIssue")
        self.assertEqual((created[0]["parent"], created[0]["labels"], created[0]["repo"]),
                         ("I_webapp_1", ["L_agent", "L_small"], "R_1"))
        self.assertTrue(created[1]["body"].startswith("Subtask of #1 (Issue 1)"))
        self.assertEqual([v["option"] for v in router.variables("Move")], ["opt-todo", "opt-todo"])
        self.assertEqual(router.variables("BlockedBy"), [{"issue": "I_new_11", "blocker": "I_new_10"}])
        self.assertIn("#11 Feature (after #10)", router.variables("Comment")[0]["body"])

    async def test_subtask_cannot_split_again(self):
        node = item(3, "Todo")
        router = Router(Project=[project_response()], ItemsById=[{"data": {"nodes": [node]}}],
                        SubtaskContext=[{"data": {"node": {"id": "I_webapp_3", "parent": {"id": "I_webapp_1"},
                                                           "subIssues": {"totalCount": 0}, "repository": {}}}}])
        adapter = GitHubAdapter(gh_config(), transport=router)
        issue = adapter.normalize(node, await adapter._project())
        plan = [{"key": "a", "title": "A", "body": "x"}, {"key": "b", "title": "B", "body": "y"}]
        result = await adapter.execute_agent_tool("tracker_create_subtasks", {"subtasks": plan}, issue)
        self.assertFalse(result.success)
        self.assertNotIn("CreateIssue", router.names())


class BoardSnapshotTests(unittest.TestCase):
    def test_board_rows_explain_why_a_card_waits(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_issues(os.path.join(tmp, "issues.yaml"), [])
            path = write_workflow(tmp, {"tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
                                        "agent": {"runtime": "acp"}, "acp": {"team": {"max_subtasks": 4}}})
            store = WorkflowStore(path)
            store.load_initial()
            orch = Orchestrator(store)
            orch.candidates = [
                make_issue("P-1", sub_issues=[BlockerRef("a", "P-2", "Done", "Base"), BlockerRef("b", "P-3", "Todo", "Feat")]),
                make_issue("P-3", parent_identifier="P-1", dispatchable=False),
                make_issue("P-9"),
            ]
            orch.candidates[1] = type(orch.candidates[1])(**{**orch.candidates[1].__dict__,
                                                             "blocked_by": [BlockerRef("a", "P-2", "In Progress")]})
            snapshot = orch.snapshot()
            rows = {r["issue_identifier"]: r for r in snapshot["board"]}
            self.assertEqual((rows["P-1"]["status"], rows["P-1"]["why"], rows["P-1"]["sub_issues_done"]),
                             ("waiting_for_team", "1 of 2 subtasks finished", 1))
            self.assertEqual((rows["P-3"]["status"], rows["P-3"]["why"], rows["P-3"]["parent_identifier"]),
                             ("blocked", "waits for P-2", "P-1"))
            self.assertEqual(rows["P-9"]["status"], "queued")
            self.assertTrue(snapshot["config"]["team_enabled"])
            self.assertEqual(snapshot["key_events"], [])

    def test_key_events_skip_tool_chatter(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_issues(os.path.join(tmp, "issues.yaml"), [])
            store = WorkflowStore(write_workflow(tmp, {"tracker": {"kind": "file", "provider": {"path": "issues.yaml"}}}))
            store.load_initial()
            orch = Orchestrator(store)
            orch._record("1", "P-1", "dispatched", "attempt=first")
            orch._record("1", "P-1", "session/update/tool_call", "tool: shell")
            orch._record("1", "P-1", "team", "team role: plan")
            snapshot = orch.snapshot()
            self.assertEqual([e["event"] for e in snapshot["key_events"]], ["team", "dispatched"])
            self.assertEqual(len(snapshot["recent_events"]), 3)


class EndToEndTeamTests(unittest.IsolatedAsyncioTestCase):
    async def test_lead_splits_team_works_lead_integrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            issues_path = os.path.join(tmp, "issues.yaml")
            write_issues(issues_path, [{"id": "1", "identifier": "PAR-1", "title": "Huge job", "state": "Todo",
                                        "labels": ["split"]}])
            capture = os.path.join(tmp, "capture.jsonl")
            path = write_workflow(tmp, {
                "tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
                "workspace": {"root": "ws"}, "polling": {"interval_ms": 200},
                "agent": {"runtime": "acp", "max_concurrent_agents": 3},
                "acp": {"command": fake_acp_command("team", capture), "team": {"max_subtasks": 4}},
            }, "Work on {{ issue.identifier }}: {{ issue.title }}")
            store = WorkflowStore(path)
            store.load_initial()
            orch = Orchestrator(store)
            await orch.start(watch_interval_s=0.2)
            try:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    issues = read_issues(issues_path)
                    if issues[0]["state"] == "Done":
                        break
                    await asyncio.sleep(0.05)
            finally:
                await orch.stop()
            issues = {i["identifier"]: i for i in read_issues(issues_path)}
            self.assertEqual({k: v["state"] for k, v in issues.items()},
                             {"PAR-1": "Done", "PAR-1.1": "Done", "PAR-1.2": "Done"})
            self.assertEqual(issues["PAR-1"]["comments"][-1]["body"], "integrated")
            with open(capture) as handle:
                records = [json.loads(line) for line in handle]
            prompts = ["".join(p["text"] for p in r["params"]["prompt"]) for r in records if r.get("method") == "session/prompt"]
            order = [p.split(":")[0].replace("Work on ", "") for p in prompts]
            self.assertEqual(order, ["PAR-1", "PAR-1.1", "PAR-1.2", "PAR-1"])  # dependency order, then integrate
            self.assertIn("team lead (planning)", prompts[0])
            self.assertIn("team member", prompts[2])
            self.assertIn("PAR-1.1: Shared base [Done]", prompts[3])
            tools = [r["_team"]["tool"] for r in records if "_team" in r]
            self.assertEqual(tools[0], "tracker_create_subtasks")
            roles = [e["message"] for e in orch.key_events if e["event"] == "team"]
            self.assertEqual(roles, ["team role: plan", "team role: subtask", "team role: subtask", "team role: integrate"])
            self.assertFalse(any(r["_team"]["reply"].get("result", {}).get("isError") for r in records if "_team" in r))


if __name__ == "__main__":
    unittest.main()
