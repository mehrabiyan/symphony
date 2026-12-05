from dataclasses import replace
import asyncio
import os
import tempfile
import time
import unittest

from symphony.orchestrator import Orchestrator, StartupError, WorkflowStore
from symphony.runner import WorkerFailure
from symphony.trackers.base import TrackerError
from symphony.scheduling import failure_backoff_ms, sort_for_dispatch

from .helpers import (
    FakeAdapter,
    fake_codex_command,
    make_issue,
    read_issues,
    register_fake_adapter,
    ts,
    write_issues,
    write_workflow,
)

register_fake_adapter()


class SchedulingTests(unittest.TestCase):
    def test_sort_priority_then_created_then_identifier(self):
        issues = [
            make_issue("Z-9", priority=None, created_at=ts(2020)),
            make_issue("B-2", priority=2, created_at=ts(2026, 3)),
            make_issue("A-1", priority=2, created_at=ts(2026, 1)),
            make_issue("C-3", priority=0, created_at=ts(2019)),  # out-of-range sorts with null
            make_issue("D-4", priority=1, created_at=None),
            make_issue("E-5", priority=2, created_at=None),
            make_issue("A-0", priority=2, created_at=ts(2026, 1)),
        ]
        self.assertEqual([i.identifier for i in sort_for_dispatch(issues)],
                         ["D-4", "A-0", "A-1", "B-2", "E-5", "C-3", "Z-9"])

    def test_backoff(self):
        self.assertEqual(failure_backoff_ms(1, 300_000), 10_000)
        self.assertEqual(failure_backoff_ms(2, 300_000), 20_000)
        self.assertEqual(failure_backoff_ms(3, 300_000), 40_000)
        self.assertEqual(failure_backoff_ms(10, 300_000), 300_000)
        self.assertEqual(failure_backoff_ms(4, 50_000), 50_000)
        self.assertEqual(failure_backoff_ms(500, 300_000), 300_000)


class ControlledWorkers:
    """worker_fn whose outcome each test controls via futures."""

    def __init__(self):
        self.contexts = {}
        self.futures = {}
        self.started = []

    async def __call__(self, ctx):
        future = asyncio.get_running_loop().create_future()
        self.contexts[ctx.issue.id] = ctx
        self.futures[ctx.issue.id] = future
        self.started.append((ctx.issue.identifier, ctx.attempt))
        return await future


class OrchestratorTestBase(unittest.IsolatedAsyncioTestCase):
    front_matter = {}

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "ws")
        front = {"tracker": {"kind": "fake"}, "workspace": {"root": self.root}, "polling": {"interval_ms": 60_000}}
        for key, value in self.front_matter.items():
            front.setdefault(key, {}).update(value)
        self.workflow_path = write_workflow(self.tmp.name, front)
        self.store = WorkflowStore(self.workflow_path)
        self.store.load_initial()
        self.adapter = FakeAdapter()
        self.workers = ControlledWorkers()
        self.orch = Orchestrator(self.store, adapter_factory=lambda cfg: self.adapter, worker_fn=self.workers)
        self.orch.adapter = self.adapter

    async def asyncTearDown(self):
        await self.orch.stop()
        self.tmp.cleanup()

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0)


class DispatchTests(OrchestratorTestBase):
    front_matter = {"agent": {"max_concurrent_agents": 3, "max_concurrent_agents_by_state": {"todo": 1}},
                    "tracker": {"required_labels": ["Agent"]}}

    async def test_eligibility_rules(self):
        self.adapter.set(make_issue("A-1", state="Todo", labels=["agent"], priority=1))
        self.adapter.set(make_issue("A-2", state="Todo", labels=["agent"], priority=2))  # per-state limit 1
        self.adapter.set(make_issue("A-3", state="In Progress", labels=["agent"], dispatchable=False))
        self.adapter.set(make_issue("A-4", state="In Progress", labels=["other"]))
        self.adapter.set(make_issue("A-5", state="In Progress", labels=["AGENT"]))
        await self.orch.on_tick()
        await self.settle()
        self.assertEqual(sorted(e.identifier for e in self.orch.running.values()), ["A-1", "A-5"])
        self.assertEqual(self.orch.claimed, {"id-A-1", "id-A-5"})
        # claimed issues are never dispatched twice
        await self.orch.on_tick()
        self.assertEqual(len(self.workers.started), 2)

    async def test_validation_failure_skips_dispatch_but_reconciles(self):
        self.adapter.set(make_issue("A-1", state="Todo", labels=["agent"]))
        await self.orch.on_tick()
        await self.settle()
        with open(self.workflow_path, "w") as handle:
            handle.write("---\ntracker: [broken\n---\nprompt")
        self.adapter.set(make_issue("A-1", state="Done", labels=["agent"]))
        self.adapter.set(make_issue("A-2", state="In Progress", labels=["agent"]))
        await self.orch.on_tick()
        await self.settle()
        self.assertIsNotNone(self.orch.last_validation_error)
        self.assertNotIn("id-A-1", self.orch.running)  # reconciliation still happened
        self.assertNotIn("id-A-2", self.orch.running)  # dispatch skipped
        self.assertEqual(self.store.config.tracker.kind, "fake")  # last known good kept

    async def test_candidate_fetch_failure_skips_tick(self):
        self.adapter.fail_states = True
        await self.orch.on_tick()
        self.assertIn("tracker_request", self.orch.last_tick_error)
        self.assertEqual(self.orch.running, {})


class RetryTests(OrchestratorTestBase):
    front_matter = {"agent": {"max_retry_backoff_ms": 25_000, "max_concurrent_agents": 1}}

    async def test_normal_exit_schedules_continuation(self):
        self.adapter.set(make_issue("A-1", state="In Progress"))
        await self.orch.on_tick()
        await self.settle()
        self.workers.futures["id-A-1"].set_result({"turns": 1})
        await self.settle()
        retry = self.orch.retry_attempts["id-A-1"]
        self.assertEqual((retry.attempt, retry.kind, retry.error), (1, "continuation", None))
        self.assertLessEqual(retry.due_at_ms - int(time.monotonic() * 1000), 1_000)
        self.assertIn("id-A-1", self.orch.claimed)
        self.assertIn("id-A-1", self.orch.completed)
        await self.orch.on_retry_timer("id-A-1")
        await self.settle()
        self.assertEqual(self.workers.started[-1], ("A-1", 1))

    async def test_abnormal_exit_backoff_and_cap(self):
        self.adapter.set(make_issue("A-1", state="In Progress"))
        await self.orch.on_tick()
        await self.settle()
        expected = [10_000, 20_000, 25_000]
        for attempt, delay in enumerate(expected, start=1):
            self.workers.futures["id-A-1"].set_exception(WorkerFailure("agent turn error: turn_failed", phase="StreamingTurn"))
            await self.settle()
            retry = self.orch.retry_attempts["id-A-1"]
            self.assertEqual(retry.attempt, attempt)
            self.assertEqual(retry.identifier, "A-1")
            self.assertIn("turn_failed", retry.error)
            remaining = retry.due_at_ms - int(time.monotonic() * 1000)
            self.assertTrue(delay - 200 <= remaining <= delay, (remaining, delay))
            await self.orch.on_retry_timer("id-A-1")
            await self.settle()
        self.assertEqual(self.orch.debug["id-A-1"].restart_count, 3)

    async def test_retry_slot_exhaustion_requeues_with_reason(self):
        self.adapter.set(make_issue("A-1", state="In Progress"))
        self.adapter.set(make_issue("A-2", state="In Progress"))
        await self.orch.on_tick()
        await self.settle()
        running_id = next(iter(self.orch.running))
        other = "id-A-2" if running_id == "id-A-1" else "id-A-1"
        self.orch.schedule_retry(other, 1, "X", "boom")
        await self.orch.on_retry_timer(other)
        retry = self.orch.retry_attempts[other]
        self.assertEqual(retry.error, "no available orchestrator slots")
        self.assertEqual(retry.attempt, 2)

    async def test_retry_releases_missing_or_inactive_and_cleans_terminal(self):
        os.makedirs(os.path.join(self.root, "A-3"))
        self.adapter.set(make_issue("A-2", state="Backlog"))
        self.adapter.set(make_issue("A-3", state="Done"))
        for issue_id in ("id-A-1", "id-A-2", "id-A-3"):
            self.orch.schedule_retry(issue_id, 1, issue_id, "x")
            await self.orch.on_retry_timer(issue_id)
            self.assertNotIn(issue_id, self.orch.claimed)
        self.assertFalse(os.path.exists(os.path.join(self.root, "A-3")))

    async def test_retry_refresh_failure_requeues(self):
        self.adapter.fail_ids = True
        self.orch.schedule_retry("id-A-1", 2, "A-1", "x")
        await self.orch.on_retry_timer("id-A-1")
        self.assertEqual(self.orch.retry_attempts["id-A-1"].attempt, 3)
        self.assertEqual(self.orch.retry_attempts["id-A-1"].error, "retry refresh failed")


class ReconcileTests(OrchestratorTestBase):
    front_matter = {"codex": {"stall_timeout_ms": 200}}

    async def start_two(self):
        self.adapter.set(make_issue("A-1", state="In Progress"))
        self.adapter.set(make_issue("A-2", state="Todo"))
        await self.orch.on_tick()
        await self.settle()
        self.assertEqual(len(self.orch.running), 2)

    async def test_no_running_is_noop(self):
        await self.orch.reconcile_running_issues()
        self.assertEqual(self.adapter.calls, [])

    async def test_running_card_pushed_back_to_first_column_is_moved_again(self):
        await self.start_two()
        moved = []

        async def mark_started(issue):
            if issue.state != "Todo":
                return issue
            moved.append(issue.identifier)
            return replace(issue, state="In Progress")

        self.adapter.mark_started = mark_started
        self.adapter.set(make_issue("A-1", state="Todo"))  # e.g. a board automation reset the column
        await self.orch.reconcile_running_issues()
        self.assertEqual(sorted(moved), ["A-1", "A-2"])
        self.assertEqual({e.issue.state for e in self.orch.running.values()}, {"In Progress"})

        async def failing(issue):
            raise TrackerError("tracker_request", "boom")

        self.adapter.mark_started = failing  # a failed move never stops the agent
        await self.orch.reconcile_running_issues()
        self.assertEqual(len(self.orch.running), 2)

    async def test_terminal_stops_and_cleans_nonactive_stops_without_cleanup(self):
        await self.start_two()
        for key in ("A-1", "A-2"):
            os.makedirs(os.path.join(self.root, key), exist_ok=True)
        self.adapter.set(make_issue("A-1", state="Done"))
        self.adapter.set(make_issue("A-2", state="Backlog"))
        await self.orch.reconcile_running_issues()
        self.assertEqual(self.orch.running, {})
        await asyncio.gather(*self.orch._stopping_tasks.values())
        self.assertFalse(os.path.exists(os.path.join(self.root, "A-1")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "A-2")))
        self.assertEqual(self.orch.claimed, set())
        self.assertEqual(self.orch.retry_attempts, {})

    async def test_active_refresh_updates_snapshot_and_missing_is_stopped(self):
        await self.start_two()
        self.adapter.set(make_issue("A-1", state="In Progress", title="Renamed"))
        del self.adapter.issues["id-A-2"]
        await self.orch.reconcile_running_issues()
        self.assertEqual(self.orch.running["id-A-1"].issue.title, "Renamed")
        self.assertNotIn("id-A-2", self.orch.running)

    async def test_refresh_failure_keeps_workers(self):
        await self.start_two()
        self.adapter.fail_ids = True
        await self.orch.reconcile_running_issues()
        self.assertEqual(len(self.orch.running), 2)

    async def test_stall_detection_kills_and_retries(self):
        await self.start_two()
        entry = self.orch.running["id-A-1"]
        self.orch._on_worker_event("id-A-1", entry.task, {"event": "notification", "method": "item/started"})
        await asyncio.sleep(0.3)
        self.orch._on_worker_event("id-A-1", entry.task, {"event": "notification", "method": "item/started"})
        await self.orch.reconcile_running_issues()
        self.assertIn("id-A-1", self.orch.running)
        self.assertNotIn("id-A-2", self.orch.running)
        retry = self.orch.retry_attempts["id-A-2"]
        self.assertEqual(retry.attempt, 1)
        self.assertIn("stalled", retry.error)
        await self.settle()
        self.assertTrue(self.workers.futures["id-A-2"].cancelled())


class TelemetryTests(OrchestratorTestBase):
    async def test_token_accounting_and_snapshot(self):
        self.adapter.set(make_issue("A-1", state="In Progress", url="https://t/A-1"))
        await self.orch.on_tick()
        await self.settle()
        entry = self.orch.running["id-A-1"]
        send = lambda event: self.orch._on_worker_event("id-A-1", entry.task, event)
        send({"event": "session_started", "session_id": "thr-turn1", "thread_id": "thr", "turn_id": "turn1"})
        send({"event": "notification", "method": "thread/tokenUsage/updated",
              "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}})
        send({"event": "notification", "method": "thread/tokenUsage/updated",
              "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}})  # repeat: no double count
        send({"event": "notification", "method": "thread/tokenUsage/updated", "message": "tokens",
              "usage": {"input_tokens": 250, "output_tokens": 40, "total_tokens": 290},
              "rate_limits": {"primary": {"usedPercent": 5}}})
        send({"event": "notification", "method": "x"})  # stale/foreign events ignored below
        self.orch._on_worker_event("id-A-1", None, {"event": "session_started"})
        totals = self.orch.codex_totals
        self.assertEqual((totals["input_tokens"], totals["output_tokens"], totals["total_tokens"]), (250, 40, 290))
        snap = self.orch.snapshot()
        self.assertEqual(snap["counts"]["running"], 1)
        row = snap["running"][0]
        self.assertEqual(row["turn_count"], 1)
        self.assertEqual(row["session_id"], "thr-turn1")
        self.assertEqual(row["issue_url"], "https://t/A-1")
        self.assertEqual(row["tokens"]["total_tokens"], 290)
        self.assertEqual(snap["rate_limits"], {"primary": {"usedPercent": 5}})
        self.assertIn("seconds_running", snap["codex_totals"])
        details = self.orch.issue_details("A-1")
        self.assertEqual(details["status"], "running")
        self.assertIsNone(self.orch.issue_details("NOPE-1"))


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_validation_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkflowStore(write_workflow(tmp, {"tracker": {"kind": "nope"}}))
            store.load_initial()
            orch = Orchestrator(store)
            with self.assertRaises(StartupError):
                await orch.start()

    async def test_startup_cleanup_removes_terminal_workspaces_and_tolerates_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "ws")
            for key in ("A-1", "A-2"):
                os.makedirs(os.path.join(root, key))
            store = WorkflowStore(write_workflow(tmp, {"tracker": {"kind": "fake"}, "workspace": {"root": root}}))
            store.load_initial()
            adapter = FakeAdapter(issues=[make_issue("A-1", state="Done"), make_issue("A-2", state="Todo")])
            orch = Orchestrator(store, adapter_factory=lambda cfg: adapter)
            orch.adapter = adapter
            await orch.startup_terminal_workspace_cleanup()
            self.assertFalse(os.path.exists(os.path.join(root, "A-1")))
            self.assertTrue(os.path.exists(os.path.join(root, "A-2")))
            adapter.fail_states = True
            await orch.startup_terminal_workspace_cleanup()  # logs and continues


class ReloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_reload_applies_and_invalid_keeps_last_good(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_workflow(tmp, {"tracker": {"kind": "fake"}, "polling": {"interval_ms": 1000}}, "v1")
            store = WorkflowStore(path)
            store.load_initial()
            orch = Orchestrator(store, adapter_factory=lambda cfg: FakeAdapter(cfg))
            write_workflow(tmp, {"tracker": {"kind": "fake"}, "polling": {"interval_ms": 2500},
                                 "agent": {"max_concurrent_agents": 4}}, "v2 {{ issue.identifier }}")
            os.utime(path, ns=(time.time_ns(), time.time_ns() + 5_000_000))
            self.assertTrue(store.maybe_reload())
            self.assertEqual(orch.poll_interval_ms, 2500)
            self.assertEqual(orch.max_concurrent_agents, 4)
            self.assertEqual(orch.config.prompt_template, "v2 {{ issue.identifier }}")
            with open(path, "w") as handle:
                handle.write("---\n- not a map\n---\n")
            with self.assertLogs("symphony.orchestrator", "ERROR"):
                self.assertFalse(store.maybe_reload())
            self.assertEqual(orch.poll_interval_ms, 2500)
            self.assertIn("workflow_front_matter_not_a_map", orch.validate())


class EndToEndTests(unittest.IsolatedAsyncioTestCase):
    """Real runner + fake Codex app-server + file tracker."""

    async def run_until(self, predicate, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.05)
        self.fail("condition not reached in time")

    async def test_full_cycle_tool_moves_issue_to_done_then_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            issues_path = os.path.join(tmp, "issues.yaml")
            write_issues(issues_path, [{"id": "1", "identifier": "E2E-1", "title": "Do it", "state": "Todo"}])
            hooks_log = os.path.join(tmp, "hooks.log")
            path = write_workflow(tmp, {
                "tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
                "workspace": {"root": "ws"},
                "polling": {"interval_ms": 200},
                "hooks": {"after_create": f"echo after_create >> {hooks_log}",
                          "before_run": f"echo before_run >> {hooks_log}",
                          "after_run": f"echo after_run >> {hooks_log}",
                          "before_remove": f"echo before_remove >> {hooks_log}"},
                "codex": {"command": fake_codex_command("tool"), "approval_policy": "never"},
            }, "Fix {{ issue.identifier }}: {{ issue.title }}")
            store = WorkflowStore(path)
            store.load_initial()
            orch = Orchestrator(store, logs_root=os.path.join(tmp, "logs"))
            await orch.start(watch_interval_s=0.2)
            try:
                await self.run_until(lambda: read_issues(issues_path)[0]["state"] == "Done")
                await self.run_until(lambda: not orch.running and not orch.retry_attempts and not orch.claimed)
                self.assertFalse(os.path.exists(os.path.join(tmp, "ws", "E2E-1")))
                with open(hooks_log) as handle:
                    self.assertEqual(handle.read().split(), ["after_create", "before_run", "after_run", "before_remove"])
                details = orch.issue_details("E2E-1")
                self.assertEqual(details["status"], "released")
                self.assertTrue(os.path.exists(details["logs"]["codex_session_logs"][0]["path"]))
                self.assertGreater(orch.codex_totals["total_tokens"], 0)
            finally:
                await orch.stop()

    async def test_full_cycle_with_acp_agent(self):
        from .test_acp import fake_acp_command
        with tempfile.TemporaryDirectory() as tmp:
            issues_path = os.path.join(tmp, "issues.yaml")
            write_issues(issues_path, [{"id": "1", "identifier": "ACP-1", "title": "Do it", "state": "Todo",
                                        "labels": ["model:fake/big"]}])
            path = write_workflow(tmp, {
                "tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
                "workspace": {"root": "ws"},
                "polling": {"interval_ms": 200},
                "agent": {"runtime": "acp"},
                "acp": {"command": fake_acp_command("done"), "model": "fake/small"},
            }, "Fix {{ issue.identifier }}: {{ issue.title }}")
            store = WorkflowStore(path)
            store.load_initial()
            orch = Orchestrator(store, logs_root=os.path.join(tmp, "logs"))
            await orch.start(watch_interval_s=0.2)
            try:
                await self.run_until(lambda: read_issues(issues_path)[0]["state"] == "Done")
                await self.run_until(lambda: not orch.running and not orch.retry_attempts and not orch.claimed)
                issue = read_issues(issues_path)[0]
                self.assertEqual(issue["comments"][0]["body"], "hello from the agent")
                self.assertFalse(os.path.exists(os.path.join(tmp, "ws", "ACP-1")))
                self.assertEqual(orch.codex_totals["total_tokens"], 110)
                messages = [e["message"] for e in orch.recent_events]
                self.assertIn("model: fake/big (label model:fake/big)", messages)
                config = orch.snapshot()["config"]
                self.assertEqual((config["agent_runtime"], config["agent_default_model"]), ("acp", "fake/small"))
            finally:
                await orch.stop()

    async def test_continuation_turns_up_to_max_turns(self):
        with tempfile.TemporaryDirectory() as tmp:
            issues_path = os.path.join(tmp, "issues.yaml")
            write_issues(issues_path, [{"id": "1", "identifier": "E2E-2", "title": "Long", "state": "In Progress"}])
            path = write_workflow(tmp, {
                "tracker": {"kind": "file", "provider": {"path": "issues.yaml"}},
                "workspace": {"root": "ws"}, "polling": {"interval_ms": 60_000},
                "agent": {"max_turns": 3}, "codex": {"command": fake_codex_command("ok")},
            })
            store = WorkflowStore(path)
            store.load_initial()
            orch = Orchestrator(store)
            await orch.start()
            try:
                await self.run_until(lambda: "1" in orch.retry_attempts)
                retry = orch.retry_attempts["1"]
                self.assertEqual((retry.attempt, retry.kind), (1, "continuation"))
                events = [e["event"] for e in orch.debug["1"].recent_events]
                self.assertEqual(events.count("session_started"), 3)
            finally:
                await orch.stop()


if __name__ == "__main__":
    unittest.main()
