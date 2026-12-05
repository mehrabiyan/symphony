import os
import tempfile
import unittest
from unittest import mock

from symphony.codex import AppServerSession, CodexError, ToolBinding
from symphony.config import CodexConfig
from symphony.trackers.base import ToolResult

from .helpers import fake_codex_command, make_issue, read_capture


class AppServerClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "ws")
        self.workspace = os.path.join(self.root, "ABC-1")
        os.makedirs(self.workspace)
        self.capture = os.path.join(self.tmp.name, "capture.jsonl")
        self.events = []
        self.tool_calls = []

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def _execute(self, name, arguments, issue):
        self.tool_calls.append((name, arguments, issue.identifier))
        return ToolResult(True, {"ok": True})

    def session(self, mode, *, approval_policy="never", turn_timeout_ms=5_000, read_timeout_ms=3_000,
                tools=True, secret_names=("SECRET_TOKEN",), workspace=None):
        config = CodexConfig(command=fake_codex_command(mode, self.capture), approval_policy=approval_policy,
                             turn_timeout_ms=turn_timeout_ms, read_timeout_ms=read_timeout_ms)
        specs = [{"name": "tracker_update_issue", "description": "x", "inputSchema": {"type": "object"}}] if tools else []
        binding = ToolBinding(specs=specs, secret_environment_names=list(secret_names), execute=self._execute)
        return AppServerSession(config, workspace or self.workspace, self.root, binding, self.events.append)

    def kinds(self):
        return [e["event"] for e in self.events]

    async def test_happy_path_startup_payloads_and_events(self):
        session = self.session("ok")
        with mock.patch.dict(os.environ, {"SECRET_TOKEN": "s3cr3t"}):
            thread_id = await session.start()
        try:
            self.assertEqual(thread_id, "thr_1")
            result = await session.run_turn("do the thing", make_issue("ABC-1", title="Fix it"))
            self.assertEqual(result["session_id"], "thr_1-turn_1")
            second = await session.run_turn("continue", make_issue("ABC-1"))
            self.assertEqual(second["session_id"], "thr_1-turn_2")  # same live thread
        finally:
            await session.stop()
        messages = read_capture(self.capture)
        env = next(m["_env"] for m in messages if "_env" in m)
        self.assertIsNone(env["SECRET_TOKEN"])  # tracker secrets are not inherited
        self.assertEqual(os.path.realpath(env["cwd"]), os.path.realpath(self.workspace))
        methods = [m.get("method") for m in messages if "method" in m]
        self.assertEqual(methods[:3], ["initialize", "initialized", "thread/start"])
        init = next(m for m in messages if m.get("method") == "initialize")
        self.assertEqual(init["params"]["clientInfo"]["name"], "symphony")
        thread_start = next(m for m in messages if m.get("method") == "thread/start")
        self.assertEqual(thread_start["params"]["cwd"], os.path.realpath(self.workspace))
        self.assertEqual(thread_start["params"]["approvalPolicy"], "never")
        self.assertEqual(thread_start["params"]["dynamicTools"][0]["name"], "tracker_update_issue")
        turns = [m for m in messages if m.get("method") == "turn/start"]
        self.assertEqual(turns[0]["params"]["input"], [{"type": "text", "text": "do the thing"}])
        self.assertEqual(turns[0]["params"]["title"], "ABC-1: Fix it")
        self.assertEqual(turns[0]["params"]["sandboxPolicy"]["writableRoots"], [os.path.realpath(self.workspace)])
        self.assertEqual(turns[1]["params"]["input"][0]["text"], "continue")
        self.assertIn("session_started", self.kinds())
        self.assertIn("turn_completed", self.kinds())
        usage = [e["usage"] for e in self.events if e.get("usage")]
        self.assertEqual(usage[-1], {"input_tokens": 200, "output_tokens": 100, "total_tokens": 300})
        self.assertTrue(any(e.get("rate_limits") for e in self.events))
        self.assertTrue(all(e.get("codex_app_server_pid") for e in self.events))

    async def test_dynamic_tool_call_executes_host_side(self):
        session = self.session("tool")
        await session.start()
        try:
            await session.run_turn("go", make_issue("ABC-1"))
        finally:
            await session.stop()
        self.assertEqual(self.tool_calls, [("tracker_update_issue", {"state": "Done", "comment": "finished by fake codex"}, "ABC-1")])
        response = next(m for m in read_capture(self.capture) if m.get("id") == 900)
        self.assertTrue(response["result"]["success"])
        self.assertEqual(response["result"]["contentItems"][0]["type"], "inputText")
        self.assertIn("tool_call_completed", self.kinds())

    async def test_unsupported_tool_call_fails_without_stalling(self):
        session = self.session("unsupported_tool")
        await session.start()
        try:
            await session.run_turn("go", make_issue())
        finally:
            await session.stop()
        response = next(m for m in read_capture(self.capture) if m.get("id") == 901)
        self.assertFalse(response["result"]["success"])
        self.assertIn("unsupported_tool_call", self.kinds())
        self.assertEqual(self.tool_calls, [])

    async def test_approvals_auto_approved_in_high_trust_mode(self):
        session = self.session("approval", approval_policy="never")
        await session.start()
        try:
            await session.run_turn("go", make_issue())
        finally:
            await session.stop()
        response = next(m for m in read_capture(self.capture) if m.get("id") == 902)
        self.assertEqual(response["result"], {"decision": "acceptForSession"})
        self.assertIn("approval_auto_approved", self.kinds())

    async def test_approval_fails_run_when_not_auto_approving(self):
        session = self.session("approval", approval_policy="on-request")
        await session.start()
        try:
            with self.assertRaises(CodexError) as ctx:
                await session.run_turn("go", make_issue())
        finally:
            await session.stop()
        self.assertEqual(ctx.exception.code, "approval_required")

    async def test_unknown_server_request_gets_error_response(self):
        session = self.session("unknown_request")
        await session.start()
        try:
            await session.run_turn("go", make_issue())
        finally:
            await session.stop()
        response = next(m for m in read_capture(self.capture) if m.get("id") == 903)
        self.assertEqual(response["error"]["code"], -32601)

    async def test_user_input_request_fails_turn(self):
        session = self.session("input")
        await session.start()
        try:
            with self.assertRaises(CodexError) as ctx:
                await session.run_turn("go", make_issue())
        finally:
            await session.stop()
        self.assertEqual(ctx.exception.code, "turn_input_required")
        self.assertIn("turn_input_required", self.kinds())

    async def test_turn_failure_timeout_and_exit(self):
        for mode, code, kwargs in (("fail", "turn_failed", {}), ("hang", "turn_timeout", {"turn_timeout_ms": 400}),
                                   ("exit", "port_exit", {})):
            with self.subTest(mode=mode):
                session = self.session(mode, **kwargs)
                await session.start()
                try:
                    with self.assertRaises(CodexError) as ctx:
                        await session.run_turn("go", make_issue())
                finally:
                    await session.stop()
                self.assertEqual(ctx.exception.code, code)
                self.assertIn("turn_ended_with_error", self.kinds())

    async def test_read_timeout_during_startup(self):
        session = self.session("silent_startup", read_timeout_ms=300)
        with self.assertRaises(CodexError) as ctx:
            await session.start()
        self.assertEqual(ctx.exception.code, "response_timeout")
        self.assertIn("startup_failed", self.kinds())

    async def test_missing_executable_maps_to_codex_not_found(self):
        config = CodexConfig(command="definitely-not-a-codex-binary app-server", read_timeout_ms=3_000)
        session = AppServerSession(config, self.workspace, self.root, ToolBinding(), self.events.append)
        with self.assertRaises(CodexError) as ctx:
            await session.start()
        self.assertEqual(ctx.exception.code, "codex_not_found")

    async def test_rejects_workspace_outside_root(self):
        session = self.session("ok", workspace=self.tmp.name)
        with self.assertRaises(CodexError) as ctx:
            await session.start()
        self.assertEqual(ctx.exception.code, "invalid_workspace_cwd")
        self.assertFalse(os.path.exists(self.capture))  # never launched


if __name__ == "__main__":
    unittest.main()
