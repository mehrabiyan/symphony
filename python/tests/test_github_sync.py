import json
import unittest

from symphony.config import ConfigError
from symphony.trackers import TrackerError
from symphony.trackers.github import GitHubAdapter

from .test_github_tracker import PROJECT_ID, Router, gh_config, item, items_page, project_response


class Rest:
    def __init__(self, invitations):
        self.invitations = invitations
        self.calls = []

    def __call__(self, method, path, payload):
        self.calls.append((method, path))
        if method == "GET":
            return 200, json.dumps(self.invitations)
        return 204, ""


def invitation(number, repo):
    return {"id": number, "repository": {"full_name": repo}}


def assigned(number, repo="mehrabiyan/webapp", status=None, on_board=True):
    items = [{"id": f"PVTI_{number}", "project": {"id": PROJECT_ID},
              "status": {"name": status} if status else None}] if on_board else []
    items.append({"id": "PVTI_other", "project": {"id": "PVT_other"}, "status": {"name": "Todo"}})
    return {"id": f"I_{number}", "number": number, "state": "OPEN", "repository": {"nameWithOwner": repo},
            "projectItems": {"nodes": items}}


def search_page(nodes):
    return {"data": {"search": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}


class ConfigTests(unittest.TestCase):
    def test_validation(self):
        GitHubAdapter.validate_config(gh_config(assignee="me", allowed_owners=["mehrabiyan"], accept_invitations=True))
        for bad in ({"allowed_owners": "mehrabiyan"}, {"allowed_owners": []}, {"auto_add": "yes"},
                    {"accept_invitations": True}, {"sync_columns": 1}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                GitHubAdapter.validate_config(gh_config(**bad))

    def test_defaults(self):
        plain = GitHubAdapter(gh_config(), transport=Router())
        self.assertEqual((plain.auto_add, plain.accept_invitations, plain.sync_columns), (False, False, True))
        team = GitHubAdapter(gh_config(assignee="me", allowed_owners=["Mehrabiyan"]), transport=Router())
        self.assertEqual((team.auto_add, team.accept_invitations, team.allowed_owners), (True, True, {"mehrabiyan"}))


class SyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_invitations_only_from_allowed_owners(self):
        rest = Rest([invitation(1, "mehrabiyan/new-repo"), invitation(2, "stranger/evil"), invitation(3, "MEHRABIYAN/x")])
        adapter = GitHubAdapter(gh_config(allowed_owners=["mehrabiyan"], accept_invitations=True, auto_add=False,
                                          sync_columns=False), transport=Router(), rest_transport=rest)
        await adapter.sync()
        self.assertEqual(rest.calls, [("GET", "/user/repository_invitations?per_page=100"),
                                      ("PATCH", "/user/repository_invitations/1"),
                                      ("PATCH", "/user/repository_invitations/3")])
        await adapter.sync()  # not every poll
        self.assertEqual(len(rest.calls), 3)

    async def test_assigned_issues_land_on_the_board_in_todo(self):
        router = Router(
            Viewer=[{"data": {"viewer": {"login": "everdesk-ai"}}}],
            Project=[project_response()],
            Assigned=[search_page([assigned(1, status="In Progress"), assigned(2, on_board=False),
                                   assigned(3, status=None), assigned(4, repo="stranger/evil", on_board=False)])],
            AddItem=[{"data": {"addProjectV2ItemById": {"item": {"id": "PVTI_2"}}}}],
            Move=[{"data": {}}, {"data": {}}],
        )
        adapter = GitHubAdapter(gh_config(assignee="me", allowed_owners=["mehrabiyan"], accept_invitations=False,
                                          sync_columns=False), transport=router)
        await adapter.sync()
        self.assertEqual(router.variables("Assigned")[0]["search"],
                         "is:issue is:open archived:false assignee:everdesk-ai user:mehrabiyan")
        self.assertEqual(router.variables("AddItem"), [{"project": PROJECT_ID, "content": "I_2"}])
        self.assertEqual([(v["item"], v["option"]) for v in router.variables("Move")],
                         [("PVTI_2", "opt-todo"), ("PVTI_3", "opt-todo")])

    async def test_closed_issues_leave_active_columns(self):
        router = Router(
            Project=[project_response()],
            Items=[items_page([item(1, "In Progress", state="CLOSED", reason="COMPLETED"),
                               item(2, "Todo", state="CLOSED", reason="NOT_PLANNED"),
                               item(3, "Done", state="CLOSED", reason="COMPLETED"),
                               item(4, None, state="CLOSED", reason="COMPLETED"),
                               item(5, "In Progress", repo="other", state="CLOSED")])],
            Move=[{"data": {}}] * 4,
        )
        adapter = GitHubAdapter(gh_config(allowed_owners=["acme"], accept_invitations=False), transport=router,
                                rest_transport=Rest([]))
        await adapter.sync()
        self.assertEqual(router.variables("Items")[0]["query"], "is:issue is:closed")
        self.assertEqual([(v["item"], v["option"]) for v in router.variables("Move")],
                         [("PVTI_webapp_1", "opt-done"), ("PVTI_webapp_2", "opt-cancel"), ("PVTI_webapp_4", "opt-done"),
                          ("PVTI_other_5", "opt-done")])

    async def test_sync_failures_are_reported_but_contained(self):
        router = Router(Project=[(500, "boom")])
        adapter = GitHubAdapter(gh_config(), transport=router, rest_transport=Rest([]))
        with self.assertRaises(TrackerError) as ctx:
            await adapter.sync()
        self.assertEqual(ctx.exception.category, "tracker_sync")

    async def test_scope_and_mark_started(self):
        router = Router(Project=[project_response()],
                        Items=[items_page([item(1, repo="webapp"), item(2, repo="evil")])])
        config = gh_config(allowed_owners=["acme"])
        adapter = GitHubAdapter(config, transport=router, rest_transport=Rest([]))
        issues = await adapter.fetch_issues_by_states(["Todo"])
        self.assertEqual([i.identifier for i in issues], ["webapp-1", "evil-2"])  # both owned by acme
        adapter.allowed_owners = {"someone-else"}
        router.queues["Items"] = [items_page([item(1)])]
        self.assertEqual(await adapter.fetch_issues_by_states(["Todo"]), [])

        node = item(7, "Todo")
        router.queues["ItemsById"] = [{"data": {"nodes": [node]}}]
        router.queues["Move"] = [{"data": {}}]
        adapter.allowed_owners = None
        started = await adapter.mark_started(adapter.normalize(node, await adapter._project()))
        self.assertEqual(started.state, "In Progress")
        self.assertEqual(router.variables("Move")[0]["option"], "opt-prog")
        again = await adapter.mark_started(started)  # already in progress: no call
        self.assertIs(again, started)
        self.assertEqual(len(router.variables("Move")), 1)


if __name__ == "__main__":
    unittest.main()
