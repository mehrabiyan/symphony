"""Agent runner: workspace + prompt + app-server session for one attempt (SPEC 10.7, 16.5)."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .acp import AcpSession, label_model
from .codex import AppServerSession, CodexError, ToolBinding
from .config import ServiceConfig
from .issue import Issue
from .logutil import kv
from .prompt import PromptError, continuation_prompt, render_prompt
from .scheduling import issue_routable, state_eligible
from .sizing import Sizer, SizingDecision
from .teamwork import PLAN, SOLO, children_pending, role_brief, role_for
from .trackers.base import TrackerAdapter, TrackerError
from .workspace import WorkspaceError, WorkspaceManager, hook_env, run_hook, run_hook_best_effort, workspace_key

log = logging.getLogger("symphony.runner")


class WorkerFailure(Exception):
    def __init__(self, reason: str, *, phase: str, code: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.phase = phase
        self.code = code


@dataclass
class WorkerContext:
    issue: Issue
    attempt: int | None
    config: ServiceConfig
    adapter: TrackerAdapter
    on_event: Callable[[dict[str, Any]], None]
    logs_root: str | None = None


def session_log_path(logs_root: str | None, identifier: str) -> str | None:
    if not logs_root:
        return None
    return os.path.join(logs_root, "codex", workspace_key(identifier), "latest.log")


async def run_agent_attempt(ctx: WorkerContext) -> dict[str, Any]:
    config = ctx.config
    issue = ctx.issue
    log_ctx = {"issue_id": issue.id, "issue_identifier": issue.identifier}

    def phase(name: str, **extra: Any) -> None:
        ctx.on_event({"event": "phase", "phase": name, "timestamp": datetime.now(timezone.utc), **extra})

    manager = WorkspaceManager(config.workspace_root, config.hooks)
    phase("PreparingWorkspace")
    try:
        workspace = await manager.create_for_issue(issue.identifier, env=hook_env(issue), **log_ctx)
    except WorkspaceError as exc:
        raise WorkerFailure(f"workspace error: {exc.message}", phase="PreparingWorkspace", code=exc.code) from exc
    phase("PreparingWorkspace", workspace_path=workspace.path)
    try:
        issue = await ctx.adapter.mark_started(issue)
    except Exception as exc:  # the board column is cosmetic: never fail the run over it
        log.warning(kv(action="mark_started", outcome="failed", reason=str(exc), **log_ctx))

    session: AppServerSession | AcpSession | None = None
    turns = 0
    try:
        try:
            await run_hook("before_run", config.hooks.before_run, workspace.path, config.hooks.timeout_ms,
                           env=hook_env(issue), **log_ctx)
        except WorkspaceError as exc:
            raise WorkerFailure(f"before_run hook error: {exc.message}", phase="PreparingWorkspace", code=exc.code) from exc

        sizing = await size_issue(ctx, workspace.path) if config.agent.runtime == "acp" else None
        role = role_for(issue, config, sizing) if config.agent.runtime == "acp" else SOLO
        if role != SOLO:
            ctx.on_event({"event": "notification", "method": "team", "timestamp": datetime.now(timezone.utc),
                          "message": f"team role: {role}", "role": role})
            log.info(kv(action="team_role", outcome=role, **log_ctx))

        phase("BuildingPrompt")
        try:
            first_prompt = render_prompt(config.prompt_template, issue, ctx.attempt) + role_brief(role, issue, config)
        except PromptError as exc:
            raise WorkerFailure(f"prompt error: {exc.message}", phase="BuildingPrompt", code=exc.code) from exc

        phase("LaunchingAgentProcess")
        binding = ToolBinding(
            specs=list(ctx.adapter.agent_tool_specs()),
            secret_environment_names=list(ctx.adapter.secret_environment_names()),
            execute=ctx.adapter.execute_agent_tool,
        )
        if config.agent.runtime == "acp":
            session = AcpSession(
                config.acp,
                workspace.path,
                config.workspace_root,
                binding,
                ctx.on_event,
                issue=issue,
                sizing=sizing,
                session_log_path=session_log_path(ctx.logs_root, issue.identifier),
                log_context=log_ctx,
            )
        else:
            session = AppServerSession(
                config.codex,
                workspace.path,
                config.workspace_root,
                binding,
                ctx.on_event,
                session_log_path=session_log_path(ctx.logs_root, issue.identifier),
                log_context=log_ctx,
            )
        phase("InitializingSession")
        try:
            await session.start()
        except CodexError as exc:
            raise WorkerFailure(f"agent session startup error: {exc.code}: {exc.detail}", phase="InitializingSession", code=exc.code) from exc

        max_turns = config.agent.max_turns
        turn_number = 1
        while True:
            prompt = first_prompt if turn_number == 1 else continuation_prompt(issue, turn_number, max_turns)
            phase("StreamingTurn", turn_number=turn_number)
            try:
                await session.run_turn(prompt, issue)
            except CodexError as exc:
                raise WorkerFailure(f"agent turn error: {exc.code}", phase="StreamingTurn", code=exc.code) from exc
            turns = turn_number

            phase("Finishing", turn_number=turn_number)
            try:
                refreshed = await ctx.adapter.fetch_issues_by_ids([issue.id])
            except TrackerError as exc:
                raise WorkerFailure(f"issue state refresh error: {exc.category}", phase="Finishing", code=exc.category) from exc
            if not refreshed:
                log.info(kv(action="worker_turn_loop", outcome="stopped", reason="issue_not_visible", **log_ctx))
                break
            issue = refreshed[0]
            ctx.on_event({"event": "issue_refreshed", "issue": issue, "timestamp": datetime.now(timezone.utc)})
            if not state_eligible(issue, config) or not issue_routable(issue, config):
                log.info(kv(action="worker_turn_loop", outcome="stopped", reason="issue_no_longer_active", state=issue.state, **log_ctx))
                break
            if children_pending(issue, config):
                log.info(kv(action="worker_turn_loop", outcome="stopped", reason="waiting_for_subtasks",
                            subtasks=len(issue.sub_issues), **log_ctx))
                break
            if role == PLAN and not issue.sub_issues:
                log.info(kv(action="worker_turn_loop", outcome="continuing", reason="lead_did_not_split", **log_ctx))
            if turn_number >= max_turns:
                log.info(kv(action="worker_turn_loop", outcome="stopped", reason="max_turns", turns=turn_number, **log_ctx))
                break
            turn_number += 1
        return {"turns": turns, "issue": issue}
    finally:
        if session is not None:
            await session.stop()
        await run_hook_best_effort("after_run", config.hooks.after_run, workspace.path, config.hooks.timeout_ms,
                                   env=hook_env(issue), **log_ctx)


async def size_issue(ctx: WorkerContext, workspace_path: str) -> SizingDecision | None:
    """Run AI sizing when enabled and no `model:` label overrides it. Never raises."""
    config = ctx.config
    if not config.acp.sizing.enabled or label_model(config.acp, ctx.issue) is not None:
        return None
    issue = ctx.issue
    log_ctx = {"issue_id": issue.id, "issue_identifier": issue.identifier}
    ctx.on_event({"event": "phase", "phase": "SizingTask", "timestamp": datetime.now(timezone.utc)})
    try:
        decision = await Sizer(config.acp.sizing, config.workspace_root).decide(issue, workspace_path)
    except Exception as exc:  # sizing must never block work
        log.warning(kv(action="sizing", outcome="failed", reason=str(exc), **log_ctx))
        return None
    if decision is None:
        ctx.on_event({"event": "notification", "method": "sizing", "timestamp": datetime.now(timezone.utc),
                      "message": "AI sizing unavailable; using the model rules"})
        return None
    model = decision.model or "the model rules"
    ctx.on_event({"event": "notification", "method": "sizing", "timestamp": datetime.now(timezone.utc),
                  "message": f"AI sized {decision.size} -> {model}: {decision.reason}"[:300],
                  "size": decision.size})
    tool_names = {spec.get("name") for spec in ctx.adapter.agent_tool_specs()}
    if not decision.cached and config.acp.sizing.comment and "tracker_update_issue" in tool_names:
        body = (f"Symphony sized this task as **{decision.size}** and will use `{model}`."
                + (f"\n\n> {decision.reason}" if decision.reason else "")
                + "\n\nAdd a `model:<id>` label to choose the model yourself.")
        try:
            result = await ctx.adapter.execute_agent_tool("tracker_update_issue", {"comment": body}, issue)
            if not result.success:
                log.warning(kv(action="sizing_comment", outcome="failed", reason=result.text()[:200], **log_ctx))
        except Exception as exc:
            log.warning(kv(action="sizing_comment", outcome="failed", reason=str(exc), **log_ctx))
    return decision
