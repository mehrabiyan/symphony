import asyncio
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from symphony import sizing
from symphony.acp import select_model
from symphony.config import AcpConfig, ConfigError, ModelRule, SizingConfig
from symphony.orchestrator import Orchestrator, WorkflowStore
from symphony.runner import WorkerContext, size_issue
from symphony.sizing import Sizer, SizingDecision, SizingError, parse_decision
from symphony.trackers.base import ToolResult

from .helpers import config_from, make_issue, read_issues, write_issues, write_workflow
from .test_acp import fake_acp_command

MODELS = {"small": "fake/small", "medium": "fake/big", "large": "fake/big"}


def sizing_config(**overrides):
    base = dict(enabled=True, endpoint="https://route.example/v1/", api_key="$SIZING_TEST_KEY", model="cheap",
                models=dict(MODELS))
    base.update(overrides)
    return SizingConfig(**base)


def completion(text):
    return 200, json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]})


class Transport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, payload, headers, timeout_s):
        self.calls.append((url, payload, headers))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class ParseTests(unittest.TestCase):
    def test_parse_decision(self):
        self.assertEqual(parse_decision('{"size": "Large", "reason": "many files"}'), ("large", "many files"))
        self.assertEqual(parse_decision('Sure!\n```json\n{"size":"small","reason":"typo"}\n```'), ("small", "typo"))
        self.assertEqual(parse_decision("medium"), ("medium", ""))
        for bad in ("", "small or large", '{"size": "huge"}', "no idea"):
            with self.subTest(bad=bad):
                with self.assertRaises(SizingError):
                    parse_decision(bad)

    def test_completion_text_plain_and_stream(self):
        self.assertEqual(sizing._completion_text(completion('{"size":"small"}')[1]), '{"size":"small"}')
        stream = "\n".join([
            'data: {"choices":[{"delta":{"role":"assistant"}}]}', "",
            'data: {"choices":[{"delta":{"content":"{\\"size\\": "}}]}', "",
            'data: {"choices":[{"delta":{"content":"\\"large\\"}"}}]}', "",
            ": x-omniroute-model=claude", "data: [DONE]",
        ])
        self.assertEqual(sizing._completion_text(stream), '{"size": "large"}')
        parts = json.dumps({"choices": [{"message": {"content": [{"type": "text", "text": "small"}]}}]})
        self.assertEqual(sizing._completion_text(parts), "small")
        with self.assertRaises(SizingError):
            sizing._completion_text("<html>")


class SizerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.repo = os.path.join(self.root, "repo-1")
        os.makedirs(os.path.join(self.repo, "src"))
        for name in ("README.md", "src/app.py"):
            with open(os.path.join(self.repo, name), "w") as handle:
                handle.write("x")
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        self.env = mock.patch.dict(os.environ, {"SIZING_TEST_KEY": "k-123"})
        self.env.start()

    async def asyncTearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    async def test_decides_caches_and_resizes_when_issue_changes(self):
        transport = Transport(completion('{"size": "large", "reason": "big API"}'),
                              completion('{"size": "small", "reason": "now tiny"}'))
        sizer = Sizer(sizing_config(), self.root, transport=transport)
        issue = make_issue("R-1", title="Add 400 endpoints")
        first = await sizer.decide(issue, self.repo)
        self.assertEqual(first, SizingDecision("large", "big API", "fake/big"))
        url, payload, headers = transport.calls[0]
        self.assertEqual(url, "https://route.example/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer k-123")
        self.assertEqual((payload["model"], payload["stream"]), ("cheap", False))
        user = payload["messages"][1]["content"]
        self.assertIn("Issue R-1: Add 400 endpoints", user)
        self.assertIn("src/app.py", user)  # repository files give the classifier context
        # Same issue again (retry/restart): cached, no request, no new comment.
        again = await Sizer(sizing_config(), self.root, transport=transport).decide(issue, self.repo)
        self.assertEqual((again.size, again.cached), ("large", True))
        self.assertEqual(len(transport.calls), 1)
        # Edited issue: sized again.
        edited = make_issue("R-1", title="Fix a typo")
        self.assertEqual((await sizer.decide(edited, self.repo)).size, "small")
        self.assertEqual(len(transport.calls), 2)

    async def test_failures_fall_back_to_none(self):
        cases = [(500, "boom"), OSError("down"), completion("I cannot decide"), (200, "<html>")]
        for response in cases:
            with self.subTest(response=response):
                sizer = Sizer(sizing_config(), os.path.join(self.root, "c"), transport=Transport(response))
                self.assertIsNone(await sizer.decide(make_issue("R-2"), self.repo))
        no_key = Sizer(sizing_config(api_key="$SIZING_UNSET_KEY"), self.root, transport=Transport())
        self.assertIsNone(await no_key.decide(make_issue("R-3"), self.repo))

    async def test_size_without_model_mapping_keeps_rules(self):
        sizer = Sizer(sizing_config(models={"large": "fake/big"}), self.root,
                      transport=Transport(completion('{"size":"small","reason":"tiny"}')))
        decision = await sizer.decide(make_issue("R-4"), None)
        self.assertEqual((decision.size, decision.model), ("small", None))
        config = AcpConfig(model="fake/default", model_rules=(ModelRule(("bug",), "fake/rule"),))
        self.assertEqual(select_model(config, make_issue(labels=["bug"]), decision), ("fake/rule", "rule for label bug"))


class SelectModelTests(unittest.TestCase):
    def test_precedence(self):
        config = AcpConfig(model="fake/default", model_rules=(ModelRule(("bug",), "fake/rule"),))
        decision = SizingDecision("large", "r", "fake/big")
        self.assertEqual(select_model(config, make_issue(labels=["bug"]), decision), ("fake/big", "AI sizing: large"))
        self.assertEqual(select_model(config, make_issue(labels=["bug", "model:x/y"]), decision), ("x/y", "label model:x/y"))


class ConfigTests(unittest.TestCase):
    base = {"tracker": {"kind": "file", "provider": {"path": "issues.yaml"}}, "agent": {"runtime": "acp"}}

    def test_parse(self):
        config = config_from({**self.base, "acp": {"sizing": {
            "endpoint": "https://route.example/v1", "api_key": "$K", "model": "cheap",
            "models": {"Small": "a/b", "large": "c/d"}, "comment": False}}})
        self.assertTrue(config.acp.sizing.enabled)
        self.assertEqual(config.acp.sizing.models, {"small": "a/b", "large": "c/d"})
        self.assertFalse(config.acp.sizing.comment)
        off = config_from({**self.base, "acp": {"sizing": {"enabled": False, "models": "ignored"}}})
        self.assertFalse(off.acp.sizing.enabled)
        self.assertFalse(config_from(self.base).acp.sizing.enabled)

    def test_validation(self):
        good = {"endpoint": "https://e/v1", "model": "cheap", "models": {"small": "a/b"}}
        bad = [{**good, "endpoint": ""}, {**good, "model": None}, {**good, "models": {}},
               {**good, "models": {"huge": "a/b"}}, {**good, "models": {"small": ""}},
               {**good, "enabled": "yes"}, {**good, "comment": "no"}, {**good, "api_key": 5}]
        for sizing_raw in bad:
            with self.subTest(sizing=sizing_raw):
                with self.assertRaises(ConfigError):
                    config_from({**self.base, "acp": {"sizing": sizing_raw}})


class FakeAdapter:
    def __init__(self, tools=("tracker_update_issue",)):
        self.tools = tools
        self.calls = []

    def agent_tool_specs(self):
        return [{"name": name} for name in self.tools]

    async def execute_agent_tool(self, name, arguments, issue):
        self.calls.append((name, arguments))
        return ToolResult(True, {"ok": True})


class RunnerSizingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"SIZING_TEST_KEY": "k"})
        self.env.start()

    async def asyncTearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def ctx(self, issue, adapter, **sizing_overrides):
        config = config_from({"tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
                              "workspace": {"root": self.tmp.name}, "agent": {"runtime": "acp"},
                              "acp": {"sizing": {"endpoint": "https://e/v1", "api_key": "$SIZING_TEST_KEY",
                                                 "model": "cheap", "models": MODELS, **sizing_overrides}}})
        self.events = []
        return WorkerContext(issue=issue, attempt=None, config=config, adapter=adapter, on_event=self.events.append)

    async def test_comment_once_and_events(self):
        adapter = FakeAdapter()
        transport = Transport(completion('{"size":"medium","reason":"a few files"}'))
        with mock.patch.object(sizing, "_urllib_transport", transport):
            first = await size_issue(self.ctx(make_issue("S-1"), adapter), None)
            second = await size_issue(self.ctx(make_issue("S-1"), adapter), None)  # retry: cached
        self.assertEqual((first.size, first.model, second.cached), ("medium", "fake/big", True))
        self.assertEqual(len(adapter.calls), 1)
        name, arguments = adapter.calls[0]
        self.assertEqual(name, "tracker_update_issue")
        self.assertIn("**medium**", arguments["comment"])
        self.assertIn("`fake/big`", arguments["comment"])
        self.assertIn("> a few files", arguments["comment"])
        messages = [e.get("message") for e in self.events if e["event"] == "notification"]
        self.assertIn("AI sized medium -> fake/big: a few files", messages)

    async def test_label_override_skips_sizing_and_no_comment_option(self):
        adapter = FakeAdapter()
        transport = Transport()
        with mock.patch.object(sizing, "_urllib_transport", transport):
            self.assertIsNone(await size_issue(self.ctx(make_issue("S-2", labels=["model:x/y"]), adapter), None))
        self.assertEqual(transport.calls, [])
        transport = Transport(completion("small"))
        with mock.patch.object(sizing, "_urllib_transport", transport):
            decision = await size_issue(self.ctx(make_issue("S-3"), adapter, comment=False), None)
        self.assertEqual(decision.size, "small")
        self.assertEqual(adapter.calls, [])

    async def test_failure_and_trackers_without_comment_tool(self):
        with mock.patch.object(sizing, "_urllib_transport", Transport((503, "busy"))):
            self.assertIsNone(await size_issue(self.ctx(make_issue("S-4"), FakeAdapter()), None))
        self.assertIn("AI sizing unavailable; using the model rules", [e.get("message") for e in self.events])
        adapter = FakeAdapter(tools=("linear_graphql",))
        with mock.patch.object(sizing, "_urllib_transport", Transport(completion("large"))):
            self.assertEqual((await size_issue(self.ctx(make_issue("S-5"), adapter), None)).size, "large")
        self.assertEqual(adapter.calls, [])


class EndToEndSizingTests(unittest.IsolatedAsyncioTestCase):
    async def test_sized_model_is_used_by_the_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            issues_path = os.path.join(tmp, "issues.yaml")
            write_issues(issues_path, [{"id": "1", "identifier": "SZ-1", "title": "Big job", "state": "Todo"}])
            capture = os.path.join(tmp, "capture.jsonl")
            path = write_workflow(tmp, {
                "tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
                "workspace": {"root": "ws"}, "polling": {"interval_ms": 200},
                "agent": {"runtime": "acp"},
                "acp": {"command": fake_acp_command("done", capture), "model": "fake/small",
                        "sizing": {"endpoint": "https://e/v1", "api_key": "$SIZING_TEST_KEY", "model": "cheap",
                                   "models": MODELS}},
            })
            transport = Transport(completion('{"size":"large","reason":"lots of work"}'))
            with mock.patch.dict(os.environ, {"SIZING_TEST_KEY": "k"}), \
                    mock.patch.object(sizing, "_urllib_transport", transport):
                store = WorkflowStore(path)
                store.load_initial()
                orch = Orchestrator(store)
                await orch.start(watch_interval_s=0.2)
                try:
                    deadline = time.monotonic() + 15
                    while read_issues(issues_path)[0]["state"] != "Done" and time.monotonic() < deadline:
                        await asyncio.sleep(0.05)
                    self.assertEqual(read_issues(issues_path)[0]["state"], "Done")
                finally:
                    await orch.stop()
            comments = [c["body"] for c in read_issues(issues_path)[0]["comments"]]
            self.assertIn("**large**", comments[0])  # sizing comment comes before the agent's own
            with open(capture) as handle:
                chosen = [json.loads(l) for l in handle if '"session/set_config_option"' in l]
            self.assertEqual(chosen[0]["params"]["value"], "fake/big")
            self.assertEqual(len(transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
