import json
import os
import sys
import tempfile
import unittest
from unittest import mock

from symphony.acp import AcpSession, McpToolServer, select_model
from symphony.codex import CodexError, ToolBinding
from symphony.config import AcpConfig, ConfigError, ModelRule
from symphony.trackers.base import ToolResult

from .helpers import config_from, make_issue, read_capture

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE_ACP = os.path.join(HERE, "fake_acp.py")


def fake_acp_command(mode, capture=None):
    command = f"{sys.executable} {FAKE_ACP} --mode {mode}"
    return command + (f" --capture {capture}" if capture else "")


class ModelSelectionTests(unittest.TestCase):
    def test_label_override_then_rules_then_default(self):
        config = AcpConfig(model="fake/default", model_rules=(ModelRule(labels=("bug", "small"), model="fake/small"),
                                                               ModelRule(labels=("feature",), model="fake/big")))
        self.assertEqual(select_model(config, make_issue(labels=["agent"])), ("fake/default", "default"))
        self.assertEqual(select_model(config, make_issue(labels=["small", "feature"])), ("fake/small", "rule for label small"))
        self.assertEqual(select_model(config, make_issue(labels=["feature"])), ("fake/big", "rule for label feature"))
        self.assertEqual(select_model(config, make_issue(labels=["bug", "model:openai/gpt-5.5"])),
                         ("openai/gpt-5.5", "label model:openai/gpt-5.5"))
        self.assertEqual(select_model(AcpConfig(), make_issue(labels=["model:"])), (None, "agent default"))
        self.assertEqual(select_model(AcpConfig(model_label_prefix=None), make_issue(labels=["model:x/y"])),
                         (None, "agent default"))

    def test_config_parsing_and_validation(self):
        config = config_from({
            "tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
            "agent": {"runtime": "ACP"},
            "acp": {"command": "opencode acp", "model": " openai/gpt-5.4 ",
                    "model_rules": [{"labels": ["Bug"], "model": "openai/gpt-5.4-mini"}, {"labels": "docs", "model": "x/y"}],
                    "model_label_prefix": "Model:", "permission_policy": "Reject", "stall_timeout_ms": 0},
        })
        self.assertEqual(config.agent.runtime, "acp")
        self.assertEqual(config.acp.model, "openai/gpt-5.4")
        self.assertEqual(config.acp.model_rules, (ModelRule(("bug",), "openai/gpt-5.4-mini"), ModelRule(("docs",), "x/y")))
        self.assertEqual(config.acp.model_label_prefix, "model:")
        self.assertEqual(config.acp.permission_policy, "reject")
        self.assertEqual(config.stall_timeout_ms, 0)
        self.assertEqual(config.agent_command, "opencode acp")
        codex = config_from({"tracker": {"kind": "file", "provider": {"path": "issues.yaml"}}})
        self.assertEqual(codex.agent.runtime, "codex")
        self.assertEqual(codex.agent_command, "codex app-server")
        bad = [
            {"agent": {"runtime": "claude"}},
            {"acp": {"model": ""}},
            {"acp": {"model_rules": [{"labels": [], "model": "x"}]}},
            {"acp": {"model_rules": [{"labels": ["bug"]}]}},
            {"acp": {"model_rules": "bug"}},
            {"acp": {"permission_policy": "ask"}},
            {"acp": {"command": 5}},
        ]
        for override in bad:
            with self.subTest(override=override):
                with self.assertRaises(ConfigError):
                    config_from({"tracker": {"kind": "file", "provider": {"path": "issues.yaml"}}, **override})


class McpServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_protocol(self):
        calls = []

        async def on_call(name, arguments):
            calls.append((name, arguments))
            return ToolResult(name == "ok_tool", {"done": True})

        server = McpToolServer(ToolBinding(specs=[{"name": "ok_tool", "description": "d"}]), on_call)
        init = await server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-11-25")
        self.assertIsNone(await server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        tools = await server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(tools["result"]["tools"], [{"name": "ok_tool", "description": "d",
                                                    "inputSchema": {"type": "object", "properties": {}}}])
        ok = await server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ok_tool", "arguments": {"a": 1}}})
        self.assertFalse(ok["result"]["isError"])
        self.assertEqual(json.loads(ok["result"]["content"][0]["text"]), {"done": True})
        self.assertEqual(calls, [("ok_tool", {"a": 1})])
        self.assertEqual((await server.handle({"jsonrpc": "2.0", "id": 4, "method": "nope"}))["error"]["code"], -32601)
        self.assertEqual((await server.handle({"jsonrpc": "2.0", "id": 5, "method": "ping"}))["result"], {})


class AcpSessionTests(unittest.IsolatedAsyncioTestCase):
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

    def session(self, mode, *, issue=None, tools=True, turn_timeout_ms=5_000, read_timeout_ms=5_000, **config):
        config = AcpConfig(command=fake_acp_command(mode, self.capture), turn_timeout_ms=turn_timeout_ms,
                           read_timeout_ms=read_timeout_ms, **config)
        specs = [{"name": "tracker_update_issue", "description": "x", "inputSchema": {"type": "object"}}] if tools else []
        binding = ToolBinding(specs=specs, secret_environment_names=["SECRET_TOKEN"], execute=self._execute)
        return AcpSession(config, self.workspace, self.root, binding, self.events.append,
                          issue=issue or make_issue("ABC-1"))

    def kinds(self):
        return [e["event"] for e in self.events]

    def messages(self):
        return [e.get("message") for e in self.events if not e.get("quiet")]

    async def test_happy_path_model_tools_permissions_and_usage(self):
        session = self.session("ok", issue=make_issue("ABC-1", labels=["agent", "model:fake/big"]), model="fake/small")
        with mock.patch.dict(os.environ, {"SECRET_TOKEN": "s3cr3t"}):
            self.assertEqual(await session.start(), "sess-1")
        try:
            first = await session.run_turn("do the thing", make_issue("ABC-1"))
            second = await session.run_turn("continue", make_issue("ABC-1"))
        finally:
            await session.stop()
        self.assertEqual((first["session_id"], second["session_id"]), ("sess-1-1", "sess-1-2"))
        self.assertEqual(session.model, "fake/big")
        captured = read_capture(self.capture)
        env = next(m["_env"] for m in captured if "_env" in m)
        self.assertIsNone(env["SECRET_TOKEN"])  # tracker secrets never reach the agent
        self.assertEqual(os.path.realpath(env["cwd"]), os.path.realpath(self.workspace))
        methods = [m.get("method") for m in captured if "method" in m]
        self.assertEqual(methods[:3], ["initialize", "session/new", "session/set_config_option"])
        new = next(m for m in captured if m.get("method") == "session/new")
        self.assertEqual(new["params"]["cwd"], os.path.realpath(self.workspace))
        server = new["params"]["mcpServers"][0]
        self.assertEqual((server["name"], server["args"][:2]), ("symphony", ["-m", "symphony.mcp_bridge"]))
        self.assertFalse(server["args"][2].startswith(self.root))  # socket lives outside the workspace
        chosen = next(m for m in captured if m.get("method") == "session/set_config_option")
        self.assertEqual(chosen["params"], {"sessionId": "sess-1", "configId": "model", "value": "fake/big"})
        self.assertEqual(next(m["_permission_answer"] for m in captured if "_permission_answer" in m)["result"],
                         {"outcome": {"outcome": "selected", "optionId": "always"}})
        self.assertEqual(next(m["_fs_answer"] for m in captured if "_fs_answer" in m)["error"]["code"], -32601)
        mcp = next(m["_mcp"] for m in captured if "_mcp" in m)
        self.assertEqual([t["name"] for t in mcp["tools"]["result"]["tools"]], ["tracker_update_issue"])
        self.assertFalse(mcp["call"]["result"]["isError"])
        self.assertTrue(mcp["bad"]["result"]["isError"])
        self.assertEqual(mcp["unknown"]["error"]["code"], -32601)
        self.assertEqual(self.tool_calls, [("tracker_update_issue", {"comment": "hello from the agent"}, "ABC-1")])
        prompts = [m for m in captured if m.get("method") == "session/prompt"]
        self.assertEqual(prompts[0]["params"]["prompt"], [{"type": "text", "text": "do the thing"}])
        self.assertIn("session/cancel", methods)  # stop() cancels the session
        # usage is per turn in ACP and accumulated into absolute session totals
        usages = [e["usage"] for e in self.events if e["event"] == "turn_completed"]
        self.assertEqual(usages, [{"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
                                  {"input_tokens": 300, "output_tokens": 20, "total_tokens": 320}])
        self.assertEqual(self.kinds().count("session_started"), 2)
        self.assertIn("model: fake/big (label model:fake/big)", self.messages())
        self.assertIn("tool: Edit hello.py", self.messages())
        self.assertIn("tool completed: Edit hello.py", self.messages())
        self.assertIn("plan: 1/2 steps done", self.messages())
        self.assertIn("turn completed (end_turn): All done.", self.messages())
        self.assertIn("approval_auto_approved", self.kinds())
        self.assertIn("tool_call_completed", self.kinds())
        self.assertIn("unsupported_tool_call", self.kinds())
        self.assertFalse(os.path.exists(os.path.dirname(server["args"][2])))  # socket dir removed on stop

    async def test_reject_policy_and_case_insensitive_model(self):
        session = self.session("ok", model="OTHER/mixed-case", permission_policy="reject")
        await session.start()
        try:
            await session.run_turn("go", make_issue("ABC-1"))
        finally:
            await session.stop()
        captured = read_capture(self.capture)
        chosen = next(m for m in captured if m.get("method") == "session/set_config_option")
        self.assertEqual(chosen["params"]["value"], "other/Mixed-Case")
        self.assertEqual(next(m["_permission_answer"] for m in captured if "_permission_answer" in m)["result"],
                         {"outcome": {"outcome": "selected", "optionId": "no"}})
        self.assertIn("approval_rejected", self.kinds())

    async def test_legacy_models_api(self):
        session = self.session("legacy_models", model="fake/big", tools=False)
        await session.start()
        await session.stop()
        captured = read_capture(self.capture)
        chosen = next(m for m in captured if m.get("method") == "session/set_model")
        self.assertEqual(chosen["params"], {"sessionId": "sess-1", "modelId": "fake/big"})
        new = next(m for m in captured if m.get("method") == "session/new")
        self.assertEqual(new["params"]["mcpServers"], [])  # no tracker tools -> no MCP server

    async def test_no_model_configured_keeps_agent_default(self):
        session = self.session("ok", tools=False)
        await session.start()
        await session.stop()
        self.assertEqual(session.model, "fake/small")
        methods = [m.get("method") for m in read_capture(self.capture) if "method" in m]
        self.assertNotIn("session/set_config_option", methods)

    async def test_unavailable_model_fails_startup(self):
        for mode in ("ok", "no_models"):
            with self.subTest(mode=mode):
                self.events.clear()
                session = self.session(mode, model="fake/huge", tools=False)
                with self.assertRaises(CodexError) as ctx:
                    await session.start()
                self.assertEqual(ctx.exception.code, "model_unavailable")
                self.assertIn("startup_failed", self.kinds())
                self.assertIsNotNone(session.proc.returncode)  # agent process was stopped

    async def test_auth_error_refusal_and_exit(self):
        cases = [("auth", "auth_required"), ("refusal", "turn_failed"), ("exit", "port_exit")]
        for mode, code in cases:
            with self.subTest(mode=mode):
                self.events.clear()
                session = self.session(mode, tools=False)
                await session.start()
                try:
                    with self.assertRaises(CodexError) as ctx:
                        await session.run_turn("go", make_issue("ABC-1"))
                    self.assertEqual(ctx.exception.code, code)
                finally:
                    await session.stop()

    async def test_turn_and_startup_timeouts(self):
        session = self.session("hang", tools=False, turn_timeout_ms=300)
        await session.start()
        try:
            with self.assertRaises(CodexError) as ctx:
                await session.run_turn("go", make_issue("ABC-1"))
            self.assertEqual(ctx.exception.code, "turn_timeout")
        finally:
            await session.stop()
        session = self.session("silent_init", tools=False, read_timeout_ms=300)
        with self.assertRaises(CodexError) as ctx:
            await session.start()
        self.assertEqual(ctx.exception.code, "response_timeout")

    async def test_missing_command_and_bad_workspace(self):
        config = AcpConfig(command="definitely-not-an-acp-agent-binary", read_timeout_ms=3_000)
        session = AcpSession(config, self.workspace, self.root, ToolBinding(), self.events.append, issue=make_issue())
        with self.assertRaises(CodexError) as ctx:
            await session.start()
        self.assertEqual(ctx.exception.code, "agent_not_found")
        outside = tempfile.mkdtemp()
        try:
            session = AcpSession(config, outside, self.root, ToolBinding(), self.events.append, issue=make_issue())
            with self.assertRaises(CodexError) as ctx:
                await session.start()
            self.assertEqual(ctx.exception.code, "invalid_workspace_cwd")
        finally:
            os.rmdir(outside)


if __name__ == "__main__":
    unittest.main()
