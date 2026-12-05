import os
import tempfile
import unittest

from symphony.config import HooksConfig
from symphony.issue import Issue
from symphony.workspace import WorkspaceError, WorkspaceManager, ensure_inside_root, hook_env, run_hook, workspace_key


class WorkspaceKeyTests(unittest.TestCase):
    def test_clean_identifier_is_unchanged_and_deterministic(self):
        self.assertEqual(workspace_key("ABC-123"), "ABC-123")
        self.assertEqual(workspace_key("a.b_c-1"), "a.b_c-1")

    def test_sanitized_identifiers_get_stable_hash_and_do_not_collide(self):
        a, b = workspace_key("team/ABC 1"), workspace_key("team:ABC/1")
        self.assertTrue(a.startswith("team_ABC_1-"))
        self.assertTrue(b.startswith("team_ABC_1-"))
        self.assertNotEqual(a, b)
        self.assertEqual(a, workspace_key("team/ABC 1"))
        self.assertRegex(a, r"^[A-Za-z0-9._-]+$")
        self.assertEqual(len(a.rsplit("-", 1)[1]), 16)  # 64 bits of hex

    def test_dot_identifiers_are_never_root_or_parent(self):
        self.assertNotIn(workspace_key("."), (".", ".."))
        self.assertNotIn(workspace_key(".."), (".", ".."))
        self.assertNotIn("/", workspace_key("../../etc"))


class ContainmentTests(unittest.TestCase):
    def test_rejects_outside_and_root_itself(self):
        with tempfile.TemporaryDirectory() as root:
            inside = os.path.join(root, "X-1")
            os.mkdir(inside)
            self.assertEqual(ensure_inside_root(inside, root), os.path.realpath(inside))
            with self.assertRaises(WorkspaceError):
                ensure_inside_root(root, root)
            with self.assertRaises(WorkspaceError):
                ensure_inside_root("/tmp", root)
            os.symlink("/", os.path.join(root, "escape"))
            with self.assertRaises(WorkspaceError):
                ensure_inside_root(os.path.join(root, "escape"), root)


class WorkspaceManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "workspaces")
        self.marker = os.path.join(self.tmp.name, "after_create.count")

    async def asyncTearDown(self):
        self.tmp.cleanup()

    def manager(self, **hooks):
        return WorkspaceManager(self.root, HooksConfig(timeout_ms=hooks.pop("timeout_ms", 5_000), **hooks))

    async def test_create_reuse_and_after_create_only_once(self):
        manager = self.manager(after_create=f"echo x >> {self.marker}; touch created.txt")
        first = await manager.create_for_issue("ABC-1")
        self.assertTrue(first.created_now)
        self.assertTrue(os.path.isfile(os.path.join(first.path, "created.txt")))
        self.assertEqual(first.path, os.path.realpath(os.path.join(self.root, "ABC-1")))
        second = await manager.create_for_issue("ABC-1")
        self.assertFalse(second.created_now)
        self.assertEqual(second.path, first.path)
        with open(self.marker) as handle:
            self.assertEqual(handle.read().count("x"), 1)

    async def test_after_create_failure_is_fatal_and_cleans_new_dir(self):
        manager = self.manager(after_create="exit 7")
        with self.assertRaises(WorkspaceError) as ctx:
            await manager.create_for_issue("ABC-2")
        self.assertEqual(ctx.exception.code, "hook_failed")
        self.assertFalse(os.path.exists(os.path.join(self.root, "ABC-2")))

    async def test_existing_non_directory_fails_safely(self):
        os.makedirs(self.root)
        path = os.path.join(self.root, "ABC-3")
        with open(path, "w") as handle:
            handle.write("not a dir")
        with self.assertRaises(WorkspaceError) as ctx:
            await self.manager().create_for_issue("ABC-3")
        self.assertEqual(ctx.exception.code, "workspace_path_not_directory")
        self.assertTrue(os.path.isfile(path))

    async def test_hook_timeout(self):
        with self.assertRaises(WorkspaceError) as ctx:
            await run_hook("before_run", "sleep 5", self.tmp.name, 200)
        self.assertEqual(ctx.exception.code, "hook_timeout")

    async def test_hook_runs_in_workspace_cwd(self):
        manager = self.manager(after_create="pwd > where.txt")
        ws = await manager.create_for_issue("ABC-4")
        with open(os.path.join(ws.path, "where.txt")) as handle:
            self.assertEqual(os.path.realpath(handle.read().strip()), ws.path)

    async def test_remove_runs_before_remove_and_ignores_failure(self):
        log_file = os.path.join(self.tmp.name, "removed.log")
        manager = self.manager(before_remove=f"echo removing >> {log_file}; exit 1")
        ws = await manager.create_for_issue("ABC-5")
        self.assertTrue(await manager.remove("ABC-5"))
        self.assertFalse(os.path.exists(ws.path))
        with open(log_file) as handle:
            self.assertIn("removing", handle.read())
        self.assertFalse(await manager.remove("ABC-5"))


if __name__ == "__main__":
    unittest.main()


class HookEnvTests(unittest.IsolatedAsyncioTestCase):
    def issue(self):
        return Issue(id="PVTI_1", identifier="webapp-12", title="T", state="Todo", dispatchable=True,
                     url="https://github.com/acme/webapp/issues/12",
                     native_ref={"repo": "acme/webapp", "number": 12, "issue-id": "I_1", "flag": True,
                                 "nested": {"x": 1}, "none": None})

    def test_hook_env_from_issue(self):
        self.assertEqual(hook_env(self.issue()), {
            "SYMPHONY_ISSUE_ID": "PVTI_1",
            "SYMPHONY_ISSUE_IDENTIFIER": "webapp-12",
            "SYMPHONY_ISSUE_STATE": "Todo",
            "SYMPHONY_ISSUE_URL": "https://github.com/acme/webapp/issues/12",
            "SYMPHONY_ISSUE_REF_REPO": "acme/webapp",
            "SYMPHONY_ISSUE_REF_NUMBER": "12",
            "SYMPHONY_ISSUE_REF_ISSUE_ID": "I_1",
        })
        self.assertEqual(hook_env(None), {})

    async def test_hooks_receive_issue_env_and_keep_service_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = WorkspaceManager(os.path.join(tmp, "ws"), HooksConfig(
                after_create='echo "$SYMPHONY_ISSUE_REF_REPO#$SYMPHONY_ISSUE_REF_NUMBER $PATH" > env.txt',
                before_remove=f'echo "$SYMPHONY_ISSUE_IDENTIFIER" > {tmp}/removed.txt'))
            env = hook_env(self.issue())
            ws = await manager.create_for_issue("webapp-12", env=env)
            with open(os.path.join(ws.path, "env.txt")) as handle:
                repo_number, path = handle.read().split(" ", 1)
            self.assertEqual(repo_number, "acme/webapp#12")
            self.assertTrue(path.strip())  # service environment is still inherited
            await manager.remove("webapp-12", env=env)
            with open(os.path.join(tmp, "removed.txt")) as handle:
                self.assertEqual(handle.read().strip(), "webapp-12")
