"""Multi-agent teamwork (`acp.team`).

A large issue gets a *lead* agent instead of a single worker. The lead plans and splits the work into
sub-issues (tracker tool `tracker_create_subtasks`) and ends its turn. Symphony then runs the subtasks
in parallel like any other card (dependencies wait for their blockers), and leaves the parent alone
while any subtask is unfinished. When all are finished, the lead is dispatched again to integrate:
merge the subtask branches, run the whole test suite, fix the seams, and close the parent.

Roles, decided per run:
- plan:      no subtasks yet, and AI sizing (or the split label) says the issue should be split,
             unless it carries the no-split label
- integrate: it has subtasks and every one is in a terminal state
- subtask:   it is itself a sub-issue: implement only its own scope
- solo:      everything else (the normal single-agent run)
"""

from __future__ import annotations

from .config import ServiceConfig
from .issue import Issue, normalize_state
from .sizing import SizingDecision

PLAN, INTEGRATE, SUBTASK, SOLO = "plan", "integrate", "subtask", "solo"


def children_pending(issue: Issue, config: ServiceConfig) -> bool:
    """True while the issue has a sub-issue that is not finished: the parent waits for its team."""
    return any(not config.tracker.is_terminal(child.state or "") for child in issue.sub_issues)


def wants_split(issue: Issue, config: ServiceConfig, sizing: SizingDecision | None) -> bool:
    team = config.acp.team
    if not team.enabled or issue.parent_identifier or issue.sub_issues:
        return False
    labels = {normalize_state(l) for l in issue.labels}
    if team.no_split_label and team.no_split_label in labels:
        return False
    if team.split_label and team.split_label in labels:
        return True
    return sizing is not None and sizing.size in team.split_sizes


def role_for(issue: Issue, config: ServiceConfig, sizing: SizingDecision | None) -> str:
    if issue.sub_issues and not children_pending(issue, config):
        return INTEGRATE
    if issue.parent_identifier:
        return SUBTASK
    if wants_split(issue, config, sizing):
        return PLAN
    return SOLO


def branch_for(identifier: str | None, config: ServiceConfig) -> str:
    return f"{config.acp.team.branch_prefix}{identifier}"


def role_brief(role: str, issue: Issue, config: ServiceConfig) -> str:
    """Instructions appended to the workflow prompt for team roles ('' for a solo run)."""
    team = config.acp.team
    if role == PLAN:
        return f"""

## Your role: team lead (planning)
This task is too large for one agent, so you lead a team of agents that work in parallel. This
section replaces the implementation steps above: do NOT implement the task yourself in this turn.
1. Move the issue to "In Progress". Read the issue and its comments, then study the repository just
   enough to plan well (structure, conventions, where the change goes, how tests run). Keep this
   focused: the subtask agents will do the detailed research for their own part.
2. Split the work into 2 to {team.max_subtasks} subtasks. Each must be a coherent, reviewable change
   one agent can finish in a single session, with its own tests. Prefer independent subtasks that
   can run at the same time. If several need shared groundwork (a base client, shared types,
   config), make that one subtask and list it in the others' `depends_on`. Avoid two subtasks
   editing the same files where you can.
3. Call `tracker_create_subtasks` once with the whole plan. Write every `body` for an agent with no
   other context: goal, exact scope and what is out of scope (siblings cover it), files and areas,
   conventions to follow, the findings it needs from your research, acceptance criteria, and how to
   test. Add an existing size label such as `small` when it clearly applies.
4. End your turn after the tool succeeds. Leave this issue "In Progress" (never "Done"): Symphony
   runs the subtasks and brings you back to integrate them when all are finished.
If, after looking, the task is actually small enough for one agent, skip the split and implement it
normally following the steps above.
"""
    if role == INTEGRATE:
        lines = "\n".join(
            f"- {c.identifier}: {c.title or ''} [{c.state}] (branch `{branch_for(c.identifier, config)}`)"
            for c in issue.sub_issues
        )
        own = branch_for(issue.identifier, config)
        return f"""

## Your role: team lead (integration)
You split this issue earlier and every subtask is now finished:
{lines}
This section replaces the implementation steps above:
1. `git fetch origin`. If `origin/{own}` exists, merge it first. Then merge each finished subtask
   branch that exists on origin (`git merge --no-edit origin/<branch>`), resolving any conflicts.
   Subtasks marked Cancelled (or with no branch) delivered nothing: check whether their part is
   still needed and do it yourself if it is small, otherwise say so in your summary.
2. Read the combined result as one change: run the full test suite and any linters, and fix
   integration problems (duplicated helpers, mismatched interfaces, missing wiring, docs).
3. Commit on the current branch. Do not push: Symphony pushes and opens one pull request for the
   whole issue.
4. Comment a short summary of the integrated result on this issue and move it to "Done".
"""
    if role == SUBTASK:
        parent_title = (issue.native_ref or {}).get("parent_title") or ""
        return f"""

## Your role: team member
This issue is one subtask of {issue.parent_identifier} ({parent_title}). Other agents are working on
the sibling subtasks at the same time, and the lead integrates everyone's branches at the end.
- Stay strictly within this subtask's scope; do not implement what sibling subtasks cover, and do not
  call `tracker_create_subtasks` (subtasks are not split again).
- Your branch already contains the work of the subtasks you depend on, where it exists. Build on it
  rather than re-creating it.
- Keep shared files (registries, indexes, configs) edits small and additive so merges stay easy.
- When done, move this subtask (not the parent) to "Done" with a short summary comment.
"""
    return ""
