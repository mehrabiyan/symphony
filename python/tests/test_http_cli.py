import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from symphony.http_server import HttpServer
from symphony.orchestrator import Orchestrator, WorkflowStore

from .helpers import FakeAdapter, make_issue, register_fake_adapter, write_issues, write_workflow

register_fake_adapter()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def request(url, method="GET"):
    req = urllib.request.Request(url, method=method, data=b"{}" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.headers, exc.read()


class HttpServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        store = WorkflowStore(write_workflow(self.tmp.name, {"tracker": {"kind": "fake"}}))
        store.load_initial()
        self.adapter = FakeAdapter(issues=[make_issue("H-1", state="Todo", url="https://t/H-1")])
        self.orch = Orchestrator(store, adapter_factory=lambda cfg: self.adapter,
                                 worker_fn=lambda ctx: asyncio.sleep(3600))
        self.orch.adapter = self.adapter
        await self.orch.on_tick()
        self.server = HttpServer(self.orch, port=0)
        self.port = await self.server.start()

    async def asyncTearDown(self):
        await self.server.stop()
        await self.orch.stop()
        self.tmp.cleanup()

    async def call(self, path, method="GET"):
        return await asyncio.to_thread(request, f"http://127.0.0.1:{self.port}{path}", method)

    async def test_endpoints(self):
        status, headers, body = await self.call("/")
        self.assertEqual(status, 200)
        self.assertIn(b"Symphony", body)
        status, _, body = await self.call("/api/v1/state")
        self.assertEqual(status, 200)
        state = json.loads(body)
        self.assertEqual(state["counts"]["running"], 1)
        self.assertEqual(state["running"][0]["issue_identifier"], "H-1")
        self.assertEqual(state["running"][0]["issue_url"], "https://t/H-1")
        for key in ("generated_at", "retrying", "codex_totals", "rate_limits"):
            self.assertIn(key, state)
        status, _, body = await self.call("/api/v1/H-1")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "running")
        status, _, body = await self.call("/api/v1/NOPE-1")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"]["code"], "issue_not_found")
        status, _, body = await self.call("/api/v1/refresh", "POST")
        self.assertEqual(status, 202)
        payload = json.loads(body)
        self.assertTrue(payload["queued"])
        self.assertEqual(payload["operations"], ["poll", "reconcile"])
        status, headers, _ = await self.call("/api/v1/refresh")
        self.assertEqual(status, 405)
        self.assertEqual(headers["Allow"], "POST")
        status, _, _ = await self.call("/api/v1/state", "POST")
        self.assertEqual(status, 405)
        status, _, _ = await self.call("/nope")
        self.assertEqual(status, 404)


class CliTests(unittest.TestCase):
    def run_cli(self, *args, cwd=None, timeout=20):
        return subprocess.run([sys.executable, "-m", "symphony", *args], cwd=cwd or ROOT, capture_output=True,
                              text=True, timeout=timeout, env={**os.environ, "PYTHONPATH": ROOT})

    def test_missing_explicit_path_and_default(self):
        result = self.run_cli("/nonexistent/WORKFLOW.md")
        self.assertEqual(result.returncode, 1)
        self.assertIn("workflow file not found", result.stderr)
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_cli(cwd=tmp)
            self.assertEqual(result.returncode, 1)
            self.assertIn("workflow file not found", result.stderr)

    def test_startup_failure_is_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_workflow(tmp, {"tracker": {"kind": "linear", "provider": {}}})
            result = self.run_cli(path)
            self.assertEqual(result.returncode, 1)
            self.assertIn("invalid_tracker_config", result.stderr)

    def test_runs_with_default_workflow_and_exits_cleanly_on_sigterm(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_issues(os.path.join(tmp, "issues.yaml"), [])
            write_workflow(tmp, {"tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
                                 "workspace": {"root": "ws"}, "server": {"port": 0}})
            proc = subprocess.Popen([sys.executable, "-m", "symphony"], cwd=tmp, stderr=subprocess.PIPE, text=True,
                                    env={**os.environ, "PYTHONPATH": ROOT})
            try:
                deadline = time.time() + 15
                url = None
                while time.time() < deadline and url is None:
                    line = proc.stderr.readline()
                    if "dashboard at" in line:
                        url = line.strip().split("dashboard at ")[1]
                self.assertIsNotNone(url, "server did not start")
                status, _, body = request(url + "api/v1/state")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["counts"]["running"], 0)
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=15), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
