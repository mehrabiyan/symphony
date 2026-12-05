"""Orchestrator: single-authority scheduler state (SPEC sections 7, 8, 16).

All state mutation happens on the asyncio event loop thread in synchronous code sections,
so mutations are serialized through one authority. Workers and timers only report back
through orchestrator methods; they never touch the state directly.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .config import ConfigError, ServiceConfig, build_config, validate_dispatch_config
from .issue import Issue, normalize_state
from .logutil import kv
from .teamwork import children_pending
from .runner import WorkerContext, WorkerFailure, run_agent_attempt, session_log_path
from .scheduling import (
    CONTINUATION_DELAY_MS,
    failure_backoff_ms,
    issue_routable,
    labels_match,
    sort_for_dispatch,
    state_eligible,
)
from .trackers import build_adapter
from .trackers.base import TrackerAdapter, TrackerError
from .workflow import WorkflowDefinition, WorkflowError, load_workflow
from .workspace import WorkspaceManager, hook_env, workspace_key

log = logging.getLogger("symphony.orchestrator")

RECENT_EVENTS_PER_ISSUE = 60
RECENT_EVENTS_GLOBAL = 200
# Per-step agent chatter; everything else (dispatch, sizing, team role, model, turn and run results) is a "key" event.
NOISY_EVENT_PREFIXES = ("session/update/tool_call", "session/update/agent_thought", "session/update/usage",
                        "session/update/available_commands", "item/", "codex/event")
WORKER_STOP_TIMEOUT_S = 30.0


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def monotonic_ms() -> int:
    return int(time.monotonic() * 1000)


class StartupError(Exception):
    pass


# --------------------------------------------------------------------------- workflow store


class WorkflowStore:
    """Holds the last known good workflow/config and reloads on change (SPEC 6.2)."""

    def __init__(self, path: str):
        self.path = path
        self.workflow: WorkflowDefinition | None = None
        self.config: ServiceConfig | None = None
        self.last_error: str | None = None
        self.last_loaded_at: datetime | None = None
        self._stamp: tuple[int, int] | None = None
        self.listeners: list[Callable[[ServiceConfig], None]] = []

    def load_initial(self) -> ServiceConfig:
        workflow = load_workflow(self.path)
        config = build_config(workflow)
        self._stamp = self._stat()
        self.workflow, self.config = workflow, config
        self.last_loaded_at = utcnow()
        return config

    def _stat(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def maybe_reload(self) -> bool:
        """Re-read the workflow if it changed. Returns True when a new config was applied."""
        stamp = self._stat()
        if stamp is not None and stamp == self._stamp and self.last_error is None:
            return False
        if stamp is None and self._stamp is None and self.last_error is not None:
            return False
        try:
            workflow = load_workflow(self.path)
            if self.workflow is not None and workflow.digest == self.workflow.digest and self.last_error is None:
                self._stamp = stamp
                return False
            config = build_config(workflow)
        except (WorkflowError, ConfigError) as exc:
            message = f"{exc.code}: {exc.message}"
            if message != self.last_error:
                log.error(kv(action="workflow_reload", outcome="failed", path=self.path, reason=message,
                             note="keeping last known good configuration"))
            self.last_error = message
            self._stamp = stamp
            return False
        changed = self.workflow is None or workflow.digest != self.workflow.digest
        self.workflow, self.config = workflow, config
        self._stamp = stamp
        if self.last_error is not None:
            log.info(kv(action="workflow_reload", outcome="recovered", path=self.path))
        self.last_error = None
        self.last_loaded_at = utcnow()
        if changed:
            log.info(kv(action="workflow_reload", outcome="applied", path=self.path))
            for listener in list(self.listeners):
                listener(config)
        return changed


# --------------------------------------------------------------------------- state records


@dataclass
class RunningEntry:
    issue: Issue
    task: asyncio.Task
    started_at: datetime
    started_mono: float
    retry_attempt: int | None
    workspace_path: str | None = None
    phase: str = "PreparingWorkspace"
    session_id: str | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    codex_app_server_pid: str | None = None
    last_codex_event: str | None = None
    last_codex_timestamp: datetime | None = None
    last_codex_mono: float | None = None
    last_codex_message: str | None = None
    codex_input_tokens: int = 0
    codex_output_tokens: int = 0
    codex_total_tokens: int = 0
    last_reported_input_tokens: int = 0
    last_reported_output_tokens: int = 0
    last_reported_total_tokens: int = 0
    turn_count: int = 0
    role: str = "solo"  # team role: solo | plan | subtask | integrate
    size: str | None = None  # AI sizing: small | medium | large
    model: str | None = None

    @property
    def identifier(self) -> str:
        return self.issue.identifier


@dataclass
class RetryEntry:
    issue_id: str
    identifier: str
    attempt: int
    due_at_ms: int
    due_at: datetime
    timer_handle: asyncio.TimerHandle | None
    error: str | None
    issue_url: str | None = None
    kind: str = "failure"


@dataclass
class IssueDebug:
    issue_id: str
    identifier: str
    url: str | None = None
    state: str | None = None
    title: str | None = None
    status: str = "idle"
    restart_count: int = 0
    current_retry_attempt: int | None = None
    last_error: str | None = None
    workspace_path: str | None = None
    last_session_id: str | None = None
    last_finished_at: datetime | None = None
    recent_events: deque = field(default_factory=lambda: deque(maxlen=RECENT_EVENTS_PER_ISSUE))


# --------------------------------------------------------------------------- orchestrator


class Orchestrator:
    def __init__(
        self,
        store: WorkflowStore,
        *,
        logs_root: str | None = None,
        adapter_factory: Callable[[Any], TrackerAdapter] = build_adapter,
        worker_fn: Callable[[WorkerContext], Any] = run_agent_attempt,
    ):
        self.store = store
        self.logs_root = logs_root
        self.adapter_factory = adapter_factory
        self.worker_fn = worker_fn
        config = store.config
        assert config is not None, "WorkflowStore must be loaded before constructing the orchestrator"
        self.config: ServiceConfig = config
        self.adapter: TrackerAdapter | None = None

        # SPEC 4.1.8 runtime state
        self.poll_interval_ms = config.poll_interval_ms
        self.max_concurrent_agents = config.agent.max_concurrent_agents
        self.running: dict[str, RunningEntry] = {}
        self.claimed: set[str] = set()
        self.retry_attempts: dict[str, RetryEntry] = {}
        self.completed: set[str] = set()
        self.codex_totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "seconds_running": 0.0}
        self.codex_rate_limits: Any = None

        # observability
        self.debug: dict[str, IssueDebug] = {}
        self.recent_events: deque = deque(maxlen=RECENT_EVENTS_GLOBAL)
        self.key_events: deque = deque(maxlen=RECENT_EVENTS_GLOBAL)
        self.candidates: list[Issue] = []  # active issues seen by the last successful poll
        self.started_at = utcnow()
        self.last_tick_at: datetime | None = None
        self.next_tick_at: datetime | None = None
        self.last_tick_error: str | None = None
        self.last_validation_error: str | None = None
        self.tick_count = 0
        self.version = 0

        self._refresh_event = asyncio.Event()
        self._refresh_pending = False
        self._stopping = False
        self._tick_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()
        self._stopping_tasks: dict[str, asyncio.Task] = {}
        store.listeners.append(self._apply_config)

    # ------------------------------------------------------------------ lifecycle

    async def start(self, *, watch_interval_s: float = 1.0) -> None:
        try:
            validate_dispatch_config(self.config)
        except ConfigError as exc:
            log.error(kv(action="startup_validation", outcome="failed", reason=f"{exc.code}: {exc.message}"))
            raise StartupError(f"{exc.code}: {exc.message}") from exc
        self.adapter = self.adapter_factory(self.config.tracker)
        log.info(kv(action="startup", outcome="validated", workflow=self.config.workflow_path,
                    tracker=self.config.tracker.kind, workspace_root=self.config.workspace_root,
                    poll_interval_ms=self.poll_interval_ms, max_concurrent_agents=self.max_concurrent_agents))
        await self.startup_terminal_workspace_cleanup()
        self._tick_task = asyncio.create_task(self._tick_loop(), name="symphony-tick")
        self._watch_task = asyncio.create_task(self._watch_loop(watch_interval_s), name="symphony-watch")

    async def stop(self) -> None:
        self._stopping = True
        for task in (self._tick_task, self._watch_task):
            if task:
                task.cancel()
        for entry in self.retry_attempts.values():
            if entry.timer_handle:
                entry.timer_handle.cancel()
        self.retry_attempts.clear()
        tasks = [entry.task for entry in self.running.values()]
        for entry in list(self.running.values()):
            self._add_runtime(entry)
            entry.task.cancel()
        self.running.clear()
        tasks += list(self._stopping_tasks.values()) + list(self._background)
        if tasks:
            await asyncio.wait(tasks, timeout=WORKER_STOP_TIMEOUT_S)
        log.info(kv(action="shutdown", outcome="completed"))

    def _spawn(self, coro, name: str | None = None) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    def notify_observers(self) -> None:
        self.version += 1

    # ------------------------------------------------------------------ config

    def _apply_config(self, config: ServiceConfig) -> None:
        previous = self.config
        self.config = config
        self.poll_interval_ms = config.poll_interval_ms
        self.max_concurrent_agents = config.agent.max_concurrent_agents
        if previous.tracker != config.tracker or self.adapter is None:
            try:
                self.adapter = self.adapter_factory(config.tracker)
            except Exception as exc:  # unsupported kind etc.; validation will surface it
                log.error(kv(action="rebuild_tracker_adapter", outcome="failed", reason=str(exc)))
        if previous.poll_interval_ms != config.poll_interval_ms:
            self._refresh_event.set()  # re-arm the tick timer with the new cadence
        self.notify_observers()

    async def _watch_loop(self, interval_s: float) -> None:
        while not self._stopping:
            await asyncio.sleep(interval_s)
            try:
                self.store.maybe_reload()
            except Exception:
                log.exception(kv(action="workflow_watch", outcome="failed"))

    def validate(self) -> str | None:
        if self.store.last_error:
            return f"workflow reload failed: {self.store.last_error}"
        try:
            validate_dispatch_config(self.config)
        except ConfigError as exc:
            return f"{exc.code}: {exc.message}"
        if self.adapter is None:
            return "tracker adapter unavailable"
        return None

    # ------------------------------------------------------------------ poll loop

    def request_refresh(self) -> bool:
        """Queue an immediate poll + reconcile. Returns True when coalesced into a pending request."""
        coalesced = self._refresh_pending
        self._refresh_pending = True
        self._refresh_event.set()
        return coalesced

    async def _tick_loop(self) -> None:
        while not self._stopping:
            self._refresh_event.clear()
            self._refresh_pending = False
            try:
                await self.on_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the loop must survive anything
                self.last_tick_error = f"{type(exc).__name__}: {exc}"
                log.exception(kv(action="tick", outcome="failed", reason=self.last_tick_error))
            interval_s = self.poll_interval_ms / 1000.0
            self.next_tick_at = utcnow() + timedelta(seconds=interval_s)
            try:
                await asyncio.wait_for(self._refresh_event.wait(), timeout=interval_s)
            except asyncio.TimeoutError:
                pass

    async def on_tick(self) -> None:
        self.tick_count += 1
        self.last_tick_at = utcnow()
        self.store.maybe_reload()  # defensive reload in case watch events were missed
        await self.reconcile_running_issues()

        problem = self.validate()
        if problem:
            if problem != self.last_validation_error:
                log.error(kv(action="dispatch_validation", outcome="failed", reason=problem, note="dispatch skipped"))
            self.last_validation_error = problem
            self.notify_observers()
            return
        if self.last_validation_error:
            log.info(kv(action="dispatch_validation", outcome="recovered"))
        self.last_validation_error = None

        adapter = self.adapter
        try:
            await adapter.sync()
        except Exception as exc:  # housekeeping never blocks dispatch
            reason = exc.message if isinstance(exc, TrackerError) else f"{type(exc).__name__}: {exc}"
            log.warning(kv(action="tracker_sync", outcome="failed", reason=reason))
        try:
            issues = await adapter.fetch_issues_by_states(list(self.config.tracker.active_states))
        except TrackerError as exc:
            self.last_tick_error = f"{exc.category}: {exc.message}"
            log.error(kv(action="fetch_candidates", outcome="failed", category=exc.category, reason=exc.message))
            self.notify_observers()
            return
        except Exception as exc:
            self.last_tick_error = f"{type(exc).__name__}: {exc}"
            log.exception(kv(action="fetch_candidates", outcome="failed"))
            self.notify_observers()
            return
        self.last_tick_error = None
        self.candidates = sort_for_dispatch(issues)

        for issue in self.candidates:
            if self._available_slots() <= 0:
                break
            if self.should_dispatch(issue):
                self.dispatch_issue(issue, attempt=None)
        self.notify_observers()

    # ------------------------------------------------------------------ eligibility

    def _available_slots(self) -> int:
        return max(self.max_concurrent_agents - len(self.running), 0)

    def _state_slots_available(self, state: str) -> bool:
        limit = self.config.max_for_state(state)
        wanted = normalize_state(state)
        in_state = sum(1 for e in self.running.values() if normalize_state(e.issue.state) == wanted)
        return in_state < limit

    def _slots_available_for(self, issue: Issue) -> bool:
        return self._available_slots() > 0 and self._state_slots_available(issue.state)

    def should_dispatch(self, issue: Issue) -> bool:
        if not issue.has_required_fields():
            return False
        if not state_eligible(issue, self.config) or not issue_routable(issue, self.config):
            return False
        if issue.id in self.running or issue.id in self.claimed:
            return False
        if children_pending(issue, self.config):
            return False  # a lead waits while its subtasks are worked on
        return self._slots_available_for(issue)

    # ------------------------------------------------------------------ dispatch

    def dispatch_issue(self, issue: Issue, attempt: int | None) -> None:
        config, adapter = self.config, self.adapter
        holder: dict[str, asyncio.Task] = {}

        def on_event(event: dict[str, Any]) -> None:
            self._on_worker_event(issue.id, holder.get("task"), event)

        ctx = WorkerContext(issue=issue, attempt=attempt, config=config, adapter=adapter,
                            on_event=on_event, logs_root=self.logs_root)
        try:
            task = asyncio.create_task(self.worker_fn(ctx), name=f"worker-{issue.identifier}")
        except Exception as exc:
            log.error(kv(action="dispatch", outcome="failed", issue_id=issue.id, issue_identifier=issue.identifier, reason=str(exc)))
            self.schedule_retry(issue.id, (attempt or 0) + 1, issue.identifier, "failed to spawn agent", issue_url=issue.url)
            return
        holder["task"] = task
        self.running[issue.id] = RunningEntry(
            issue=issue, task=task, started_at=utcnow(), started_mono=time.monotonic(), retry_attempt=attempt
        )
        self.claimed.add(issue.id)
        existing = self.retry_attempts.pop(issue.id, None)
        if existing and existing.timer_handle:
            existing.timer_handle.cancel()
        task.add_done_callback(lambda t, issue_id=issue.id: self._on_worker_exit(issue_id, t))

        debug = self._debug_for(issue)
        debug.status = "running"
        debug.current_retry_attempt = attempt
        if attempt is not None:
            debug.restart_count += 1
        self._record(issue.id, issue.identifier, "dispatched", f"attempt={attempt if attempt is not None else 'first'}")
        log.info(kv(action="dispatch", outcome="started", issue_id=issue.id, issue_identifier=issue.identifier,
                    state=issue.state, attempt=attempt))
        self.notify_observers()

    # ------------------------------------------------------------------ worker reports

    def _on_worker_event(self, issue_id: str, task: asyncio.Task | None, event: dict[str, Any]) -> None:
        entry = self.running.get(issue_id)
        if entry is None or task is None or entry.task is not task:
            return  # stale report from a terminated worker
        kind = event.get("event")
        if kind == "phase":
            entry.phase = event.get("phase", entry.phase)
            if event.get("workspace_path"):
                entry.workspace_path = event["workspace_path"]
                self._debug_for(entry.issue).workspace_path = entry.workspace_path
            self.notify_observers()
            return
        if kind == "issue_refreshed":
            if isinstance(event.get("issue"), Issue):
                entry.issue = event["issue"]
            return
        self.handle_codex_update(entry, event)

    def handle_codex_update(self, entry: RunningEntry, event: dict[str, Any]) -> None:
        kind = str(event.get("event"))
        timestamp = event.get("timestamp") if isinstance(event.get("timestamp"), datetime) else utcnow()
        entry.last_codex_event = event.get("method") if kind == "notification" and event.get("method") else kind
        entry.last_codex_timestamp = timestamp
        entry.last_codex_mono = time.monotonic()
        if event.get("codex_app_server_pid"):
            entry.codex_app_server_pid = event["codex_app_server_pid"]
        message = event.get("message")
        if isinstance(message, str) and message and not event.get("quiet"):
            entry.last_codex_message = message
        if kind == "session_started":
            entry.session_id = event.get("session_id")
            entry.thread_id = event.get("thread_id")
            entry.turn_id = event.get("turn_id")
            entry.turn_count += 1
            entry.phase = "StreamingTurn"
            self._debug_for(entry.issue).last_session_id = entry.session_id
        for key in ("role", "size", "model"):
            if isinstance(event.get(key), str) and event[key]:
                setattr(entry, key, event[key])
        usage = event.get("usage")
        if isinstance(usage, dict):
            self._apply_absolute_usage(entry, usage)
        if event.get("rate_limits") is not None:
            self.codex_rate_limits = event["rate_limits"]
        if not event.get("quiet"):
            detail = message if isinstance(message, str) else ""
            self._record(entry.issue.id, entry.identifier, entry.last_codex_event or kind, detail,
                         session_id=entry.session_id, at=timestamp)
        if kind in ("turn_failed", "turn_cancelled", "turn_input_required", "startup_failed", "approval_required",
                    "turn_ended_with_error", "malformed"):
            log.warning(kv(action="codex_event", event=kind, issue_id=entry.issue.id, issue_identifier=entry.identifier,
                           session_id=entry.session_id, reason=event.get("reason") or message))
        self.notify_observers()

    def _apply_absolute_usage(self, entry: RunningEntry, usage: dict[str, int]) -> None:
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            value = usage.get(key)
            if not isinstance(value, int):
                continue
            last_attr = f"last_reported_{key}"
            last = getattr(entry, last_attr)
            delta = value - last if value >= last else 0
            if delta:
                self.codex_totals[key] += delta
            setattr(entry, last_attr, max(value, last))
            setattr(entry, f"codex_{key}", max(value, last))

    def _add_runtime(self, entry: RunningEntry) -> None:
        self.codex_totals["seconds_running"] += max(time.monotonic() - entry.started_mono, 0.0)

    def _on_worker_exit(self, issue_id: str, task: asyncio.Task) -> None:
        if self._stopping:
            return
        entry = self.running.get(issue_id)
        if entry is None or entry.task is not task:
            return  # already terminated by reconciliation/stall handling
        self.running.pop(issue_id)
        self._add_runtime(entry)
        debug = self._debug_for(entry.issue)
        debug.last_finished_at = utcnow()
        log_ctx = dict(issue_id=issue_id, issue_identifier=entry.identifier, session_id=entry.session_id)
        if task.cancelled():
            reason = "cancelled"
            error = None
        else:
            error = task.exception()
            reason = None
        if reason is None and error is None:
            self.completed.add(issue_id)
            debug.status = "continuation_pending"
            log.info(kv(action="worker_exit", outcome="completed", turns=entry.turn_count, **log_ctx))
            self._record(issue_id, entry.identifier, "worker_exit", "completed normally")
            self.schedule_retry(issue_id, 1, entry.identifier, None, continuation=True, issue_url=entry.issue.url)
        else:
            if isinstance(error, WorkerFailure):
                reason = error.reason
            elif error is not None:
                reason = f"{type(error).__name__}: {error}"
            debug.last_error = reason
            debug.status = "retry_pending"
            next_attempt = (entry.retry_attempt or 0) + 1
            log.warning(kv(action="worker_exit", outcome="failed", reason=reason, next_attempt=next_attempt, **log_ctx))
            if error is not None and not isinstance(error, WorkerFailure):
                log.error("unexpected worker exception", exc_info=error)
            self._record(issue_id, entry.identifier, "worker_exit", f"failed: {reason}")
            self.schedule_retry(issue_id, next_attempt, entry.identifier, f"worker exited: {reason}", issue_url=entry.issue.url)
        self.notify_observers()

    # ------------------------------------------------------------------ retries

    def schedule_retry(self, issue_id: str, attempt: int, identifier: str, error: str | None, *,
                       continuation: bool = False, issue_url: str | None = None) -> None:
        if self._stopping:
            return
        existing = self.retry_attempts.pop(issue_id, None)
        if existing and existing.timer_handle:
            existing.timer_handle.cancel()
        delay_ms = CONTINUATION_DELAY_MS if continuation else failure_backoff_ms(attempt, self.config.agent.max_retry_backoff_ms)
        loop = asyncio.get_running_loop()
        handle = loop.call_later(delay_ms / 1000.0, lambda: self._spawn(self.on_retry_timer(issue_id), name=f"retry-{identifier}"))
        self.retry_attempts[issue_id] = RetryEntry(
            issue_id=issue_id, identifier=identifier, attempt=attempt, due_at_ms=monotonic_ms() + delay_ms,
            due_at=utcnow() + timedelta(milliseconds=delay_ms), timer_handle=handle, error=error,
            issue_url=issue_url, kind="continuation" if continuation else "failure",
        )
        self.claimed.add(issue_id)
        debug = self.debug.get(issue_id)
        if debug:
            debug.current_retry_attempt = attempt
        log.info(kv(action="retry_scheduled", outcome="retrying", issue_id=issue_id, issue_identifier=identifier,
                    attempt=attempt, delay_ms=delay_ms, kind="continuation" if continuation else "failure", reason=error))

    def _release(self, issue_id: str, reason: str) -> None:
        self.claimed.discard(issue_id)
        debug = self.debug.get(issue_id)
        if debug:
            debug.status = "released"
            debug.current_retry_attempt = None
        log.info(kv(action="claim_released", outcome="released", issue_id=issue_id,
                    issue_identifier=debug.identifier if debug else None, reason=reason))

    async def on_retry_timer(self, issue_id: str) -> None:
        if self._stopping:
            return
        entry = self.retry_attempts.pop(issue_id, None)
        if entry is None:
            return
        adapter, config = self.adapter, self.config
        try:
            refreshed = await adapter.fetch_issues_by_ids([issue_id])
        except Exception as exc:
            reason = exc.message if isinstance(exc, TrackerError) else str(exc)
            log.warning(kv(action="retry_refresh", outcome="failed", issue_id=issue_id, issue_identifier=entry.identifier, reason=reason))
            if issue_id not in self.running and issue_id not in self.retry_attempts:
                self.schedule_retry(issue_id, entry.attempt + 1, entry.identifier, "retry refresh failed", issue_url=entry.issue_url)
            return
        if self._stopping or issue_id in self.running or issue_id in self.retry_attempts:
            return  # state moved on while we were waiting for the tracker
        issue = next((i for i in refreshed if i.id == issue_id), None)
        if issue is None:
            self._release(issue_id, "issue no longer visible")
            self.notify_observers()
            return
        self._debug_for(issue)
        if config.tracker.is_terminal(issue.state):
            await WorkspaceManager(config.workspace_root, config.hooks).remove(
                issue.identifier, env=hook_env(issue), issue_id=issue.id, issue_identifier=issue.identifier)
            self._release(issue_id, f"terminal state {issue.state}")
            self.notify_observers()
            return
        if not state_eligible(issue, config) or not issue_routable(issue, config):
            self._release(issue_id, f"not active or routable (state={issue.state})")
            self.notify_observers()
            return
        if children_pending(issue, config):
            self._release(issue_id, "waiting for its subtasks")  # polling dispatches it again when they finish
            self.notify_observers()
            return
        if not self._slots_available_for(issue):
            self.schedule_retry(issue_id, entry.attempt + 1, issue.identifier, "no available orchestrator slots", issue_url=issue.url)
            self.notify_observers()
            return
        self.dispatch_issue(issue, attempt=entry.attempt)

    # ------------------------------------------------------------------ reconciliation

    async def reconcile_running_issues(self) -> None:
        self._reconcile_stalled()
        running_ids = list(self.running.keys())
        if not running_ids:
            return
        adapter, config = self.adapter, self.config
        if adapter is None:
            return
        try:
            refreshed = await adapter.fetch_issues_by_ids(running_ids)
        except Exception as exc:
            reason = exc.message if isinstance(exc, TrackerError) else str(exc)
            log.debug(kv(action="reconcile_refresh", outcome="failed", reason=reason, note="keeping workers running"))
            return
        returned = set()
        for issue in refreshed:
            returned.add(issue.id)
            entry = self.running.get(issue.id)
            if entry is None:
                continue
            if config.tracker.is_terminal(issue.state):
                self.terminate_running_issue(issue.id, cleanup_workspace=True, reason=f"terminal state {issue.state}", issue=issue)
            elif config.tracker.is_active(issue.state) and issue_routable(issue, config):
                # Something else (a board automation, a late write from whoever created the card) can
                # put a card back in the first column after the agent started: keep it "in progress".
                try:
                    issue = await adapter.mark_started(issue)
                except Exception as exc:
                    reason = exc.message if isinstance(exc, TrackerError) else str(exc)
                    log.warning(kv(action="mark_started", outcome="failed", reason=reason, issue_identifier=issue.identifier))
                if issue.id in self.running:
                    entry.issue = issue
            elif config.tracker.is_active(issue.state):
                self.terminate_running_issue(issue.id, cleanup_workspace=False, reason="issue no longer routable", issue=issue)
            else:
                self.terminate_running_issue(issue.id, cleanup_workspace=False, reason=f"non-active state {issue.state}", issue=issue)
        for missing in set(running_ids) - returned:
            if missing in self.running:
                self.terminate_running_issue(missing, cleanup_workspace=False, reason="issue no longer visible")
        self.notify_observers()

    def _reconcile_stalled(self) -> None:
        stall_ms = self.config.stall_timeout_ms
        if stall_ms <= 0:
            return
        now = time.monotonic()
        for issue_id, entry in list(self.running.items()):
            reference = entry.last_codex_mono if entry.last_codex_mono is not None else entry.started_mono
            elapsed_ms = (now - reference) * 1000
            if elapsed_ms > stall_ms:
                self.terminate_running_issue(issue_id, cleanup_workspace=False, reason=f"stalled for {int(elapsed_ms)}ms",
                                             retry=True)

    def terminate_running_issue(self, issue_id: str, *, cleanup_workspace: bool, reason: str,
                                retry: bool = False, issue: Issue | None = None) -> None:
        entry = self.running.pop(issue_id, None)
        if entry is None:
            return
        self._add_runtime(entry)
        if issue is not None:
            entry.issue = issue
        debug = self._debug_for(entry.issue)
        debug.last_finished_at = utcnow()
        log.warning(kv(action="terminate_worker", outcome="stopping", issue_id=issue_id, issue_identifier=entry.identifier,
                       session_id=entry.session_id, reason=reason, cleanup_workspace=cleanup_workspace, retry=retry))
        self._record(issue_id, entry.identifier, "terminated", reason)
        entry.task.cancel()
        if retry:
            debug.status = "retry_pending"
            debug.last_error = reason
            next_attempt = (entry.retry_attempt or 0) + 1
            self.schedule_retry(issue_id, next_attempt, entry.identifier, f"worker exited: {reason}", issue_url=entry.issue.url)
            return
        debug.status = "stopping"
        config = self.config

        async def finish() -> None:
            try:
                await asyncio.wait({entry.task}, timeout=WORKER_STOP_TIMEOUT_S)
                if cleanup_workspace:
                    await WorkspaceManager(config.workspace_root, config.hooks).remove(
                        entry.identifier, env=hook_env(entry.issue), issue_id=issue_id, issue_identifier=entry.identifier)
            finally:
                self._stopping_tasks.pop(issue_id, None)
                if issue_id not in self.running and issue_id not in self.retry_attempts:
                    self._release(issue_id, reason)
                self.notify_observers()

        self._stopping_tasks[issue_id] = self._spawn(finish(), name=f"stop-{entry.identifier}")

    # ------------------------------------------------------------------ startup cleanup

    async def startup_terminal_workspace_cleanup(self) -> None:
        config = self.config
        if not config.tracker.terminal_states:
            return
        try:
            issues = await self.adapter.fetch_issues_by_states(list(config.tracker.terminal_states))
        except Exception as exc:
            reason = exc.message if isinstance(exc, TrackerError) else str(exc)
            log.warning(kv(action="startup_cleanup", outcome="failed", reason=reason, note="continuing startup"))
            return
        manager = WorkspaceManager(config.workspace_root, config.hooks)
        removed = 0
        for issue in issues:
            if await manager.remove(issue.identifier, env=hook_env(issue), issue_id=issue.id,
                                    issue_identifier=issue.identifier):
                removed += 1
        log.info(kv(action="startup_cleanup", outcome="completed", terminal_issues=len(issues), removed=removed))

    # ------------------------------------------------------------------ observability

    def _debug_for(self, issue: Issue) -> IssueDebug:
        debug = self.debug.get(issue.id)
        if debug is None:
            debug = self.debug[issue.id] = IssueDebug(issue_id=issue.id, identifier=issue.identifier)
        debug.identifier = issue.identifier
        debug.url = issue.url
        debug.state = issue.state
        debug.title = issue.title
        return debug

    def _record(self, issue_id: str, identifier: str, event: str, message: str = "", *,
                session_id: str | None = None, at: datetime | None = None) -> None:
        row = {"at": iso(at or utcnow()), "issue_id": issue_id, "issue_identifier": identifier,
               "event": event, "message": message, "session_id": session_id}
        self.recent_events.append(row)
        if not event.startswith(NOISY_EVENT_PREFIXES):
            self.key_events.append(row)
        debug = self.debug.get(issue_id)
        if debug:
            debug.recent_events.append(row)

    def _running_row(self, entry: RunningEntry) -> dict[str, Any]:
        return {
            "issue_id": entry.issue.id,
            "issue_identifier": entry.identifier,
            "issue_title": entry.issue.title,
            "issue_url": entry.issue.url,
            "state": entry.issue.state,
            "role": entry.role,
            "size": entry.size,
            "model": entry.model,
            "parent_identifier": entry.issue.parent_identifier,
            "phase": entry.phase,
            "session_id": entry.session_id,
            "codex_app_server_pid": entry.codex_app_server_pid,
            "turn_count": entry.turn_count,
            "retry_attempt": entry.retry_attempt,
            "last_event": entry.last_codex_event,
            "last_message": entry.last_codex_message or "",
            "started_at": iso(entry.started_at),
            "last_event_at": iso(entry.last_codex_timestamp),
            "runtime_seconds": round(time.monotonic() - entry.started_mono, 1),
            "workspace_path": entry.workspace_path,
            "tokens": {
                "input_tokens": entry.codex_input_tokens,
                "output_tokens": entry.codex_output_tokens,
                "total_tokens": entry.codex_total_tokens,
            },
        }

    def _retry_row(self, entry: RetryEntry) -> dict[str, Any]:
        return {
            "issue_id": entry.issue_id,
            "issue_identifier": entry.identifier,
            "issue_url": entry.issue_url,
            "attempt": entry.attempt,
            "kind": entry.kind,
            "due_at": iso(entry.due_at),
            "due_in_ms": max(entry.due_at_ms - monotonic_ms(), 0),
            "error": entry.error,
        }

    def _board_row(self, issue: Issue) -> dict[str, Any]:
        """One active issue from the last poll, with why it is (not) being worked on."""
        config = self.config
        running = self.running.get(issue.id)
        if running is not None:
            issue = running.issue  # fresher than the poll
        done = sum(1 for c in issue.sub_issues if config.tracker.is_terminal(c.state or ""))
        open_blockers = [b.identifier or b.id or "?" for b in issue.blocked_by
                         if not config.tracker.is_terminal(b.state or "")]
        if running is not None:
            status, why = "running", ""
        elif issue.id in self.retry_attempts:
            retry = self.retry_attempts[issue.id]
            status, why = "retrying", retry.error or ("checking for more work" if retry.kind == "continuation" else "")
        elif children_pending(issue, config):
            status, why = "waiting_for_team", f"{done} of {len(issue.sub_issues)} subtasks finished"
        elif not labels_match(issue, config.tracker.required_labels):
            status, why = "skipped", "missing a required label"
        elif not issue.dispatchable:
            status = "blocked" if open_blockers else "skipped"
            why = ("waits for " + ", ".join(open_blockers)) if open_blockers else "not assigned to the agent"
        else:
            status, why = "queued", "starts when an agent is free"
        return {
            "issue_id": issue.id,
            "issue_identifier": issue.identifier,
            "issue_title": issue.title,
            "issue_url": issue.url,
            "state": issue.state,
            "labels": list(issue.labels),
            "status": status,
            "why": why,
            "parent_identifier": issue.parent_identifier,
            "sub_issues": [{"identifier": c.identifier, "title": c.title, "state": c.state,
                            "done": config.tracker.is_terminal(c.state or "")} for c in issue.sub_issues],
            "sub_issues_done": done,
        }

    def snapshot(self) -> dict[str, Any]:
        now_mono = time.monotonic()
        active_seconds = sum(now_mono - e.started_mono for e in self.running.values())
        totals = dict(self.codex_totals)
        totals["seconds_running"] = round(totals["seconds_running"] + active_seconds, 1)
        running = sorted((self._running_row(e) for e in self.running.values()), key=lambda r: r["issue_identifier"])
        retrying = sorted((self._retry_row(e) for e in self.retry_attempts.values()), key=lambda r: r["due_in_ms"])
        return {
            "generated_at": iso(utcnow()),
            "counts": {"running": len(running), "retrying": len(retrying), "claimed": len(self.claimed),
                       "completed": len(self.completed)},
            "running": running,
            "retrying": retrying,
            "board": [self._board_row(issue) for issue in self.candidates],
            "codex_totals": totals,
            "rate_limits": self.codex_rate_limits,
            "health": {
                "workflow_path": self.config.workflow_path,
                "workflow_error": self.store.last_error,
                "workflow_loaded_at": iso(self.store.last_loaded_at),
                "validation_error": self.last_validation_error,
                "tick_error": self.last_tick_error,
                "last_tick_at": iso(self.last_tick_at),
                "next_tick_at": iso(self.next_tick_at),
                "tick_count": self.tick_count,
                "started_at": iso(self.started_at),
            },
            "config": {
                "tracker_kind": self.config.tracker.kind,
                "active_states": list(self.config.tracker.active_states),
                "terminal_states": list(self.config.tracker.terminal_states),
                "required_labels": list(self.config.tracker.required_labels),
                "poll_interval_ms": self.poll_interval_ms,
                "max_concurrent_agents": self.max_concurrent_agents,
                "max_concurrent_agents_by_state": dict(self.config.agent.max_concurrent_agents_by_state),
                "max_turns": self.config.agent.max_turns,
                "workspace_root": self.config.workspace_root,
                "codex_command": self.config.agent_command,  # kept for API compatibility
                "agent_runtime": self.config.agent.runtime,
                "agent_command": self.config.agent_command,
                "agent_default_model": self.config.acp.model if self.config.agent.runtime == "acp" else None,
                "sizing_enabled": self.config.agent.runtime == "acp" and self.config.acp.sizing.enabled,
                "team_enabled": self.config.agent.runtime == "acp" and self.config.acp.team.enabled,
                "team_max_subtasks": self.config.acp.team.max_subtasks,
                "assignee": self.config.tracker.provider.get("assignee"),
                "board_url": next(((i.native_ref or {}).get("project_url") for i in self.candidates
                                   if isinstance(i.native_ref, dict) and i.native_ref.get("project_url")), None),
            },
            "recent_events": list(self.recent_events)[-50:][::-1],
            "key_events": list(self.key_events)[-80:][::-1],
        }

    def issue_details(self, identifier: str) -> dict[str, Any] | None:
        debug = next((d for d in self.debug.values() if d.identifier == identifier), None)
        running = next((e for e in self.running.values() if e.identifier == identifier), None)
        retry = next((r for r in self.retry_attempts.values() if r.identifier == identifier), None)
        if debug is None and running is None and retry is None:
            return None
        issue_id = (running.issue.id if running else None) or (retry.issue_id if retry else None) or debug.issue_id
        if running:
            status = "running"
        elif retry:
            status = "retrying"
        elif issue_id in self._stopping_tasks:
            status = "stopping"
        else:
            status = debug.status if debug else "idle"
        workspace_path = (running.workspace_path if running else None) or (debug.workspace_path if debug else None) \
            or os.path.join(self.config.workspace_root, workspace_key(identifier))
        log_path = session_log_path(self.logs_root, identifier)
        return {
            "issue_identifier": identifier,
            "issue_id": issue_id,
            "issue_url": (running.issue.url if running else None) or (debug.url if debug else None),
            "title": (running.issue.title if running else None) or (debug.title if debug else None),
            "state": (running.issue.state if running else None) or (debug.state if debug else None),
            "status": status,
            "workspace": {"path": workspace_path},
            "attempts": {
                "restart_count": debug.restart_count if debug else 0,
                "current_retry_attempt": (retry.attempt if retry else (running.retry_attempt if running else None)),
            },
            "running": self._running_row(running) if running else None,
            "retry": self._retry_row(retry) if retry else None,
            "logs": {"codex_session_logs": [{"label": "latest", "path": log_path, "url": None}] if log_path else []},
            "recent_events": list(debug.recent_events)[::-1] if debug else [],
            "last_error": debug.last_error if debug else None,
            "tracked": {
                "claimed": issue_id in self.claimed,
                "completed": issue_id in self.completed,
                "last_session_id": debug.last_session_id if debug else None,
                "last_finished_at": iso(debug.last_finished_at) if debug else None,
            },
        }
