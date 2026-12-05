"""Workspace manager, hooks and path-safety invariants (SPEC section 9)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import signal
from dataclasses import dataclass
from typing import Any

from .config import HooksConfig
from .logutil import kv

log = logging.getLogger("symphony.workspace")

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
HOOK_OUTPUT_LOG_LIMIT = 2_000


class WorkspaceError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Workspace:
    path: str
    workspace_key: str
    created_now: bool


def workspace_key(identifier: str) -> str:
    """Sanitize to [A-Za-z0-9._-]; append a 64-bit stable hash when sanitization changed anything."""
    sanitized = _UNSAFE.sub("_", identifier)
    if sanitized != identifier or sanitized in ("", ".", ".."):
        digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:16]
        sanitized = f"{sanitized}-{digest}"
    return sanitized


def ensure_inside_root(path: str, root: str) -> str:
    """Invariant 2: the canonical workspace path must be strictly inside the canonical root."""
    real_root = os.path.realpath(os.path.abspath(root))
    real_path = os.path.realpath(os.path.abspath(path))
    if real_path == real_root:
        raise WorkspaceError("invalid_workspace_cwd", f"workspace path equals workspace root: {real_path}")
    try:
        common = os.path.commonpath([real_root, real_path])
    except ValueError:
        common = ""
    if common != real_root:
        raise WorkspaceError(
            "invalid_workspace_cwd", f"workspace path {real_path} escapes workspace root {real_root}"
        )
    return real_path


def hook_env(issue: Any) -> dict[str, str]:
    """Environment variables describing the issue, exported to every hook.

    SYMPHONY_ISSUE_ID / _IDENTIFIER / _STATE / _URL, plus one SYMPHONY_ISSUE_REF_<KEY> per scalar
    `native_ref` entry (e.g. SYMPHONY_ISSUE_REF_REPO and SYMPHONY_ISSUE_REF_NUMBER for GitHub).
    """
    if issue is None:
        return {}
    env: dict[str, str] = {}
    for key in ("id", "identifier", "state", "url"):
        value = getattr(issue, key, None)
        if isinstance(value, str):
            env[f"SYMPHONY_ISSUE_{key.upper()}"] = value
    native = getattr(issue, "native_ref", None)
    if isinstance(native, dict):
        for key, value in native.items():
            name = re.sub(r"[^A-Za-z0-9]+", "_", str(key)).strip("_").upper()
            if name and isinstance(value, (str, int)) and not isinstance(value, bool):
                env[f"SYMPHONY_ISSUE_REF_{name}"] = str(value)
    return env


async def run_hook(name: str, script: str | None, cwd: str, timeout_ms: int, *,
                   env: dict[str, str] | None = None, **context) -> None:
    """Run a hook via `bash -lc` in `cwd`. Raises WorkspaceError on failure/timeout."""
    if not script:
        return
    log.info(kv(action="hook", hook=name, outcome="started", cwd=cwd, **context))
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash",
            "-lc",
            script,
            cwd=cwd,
            env={**os.environ, **env} if env else None,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        log.error(kv(action="hook", hook=name, outcome="failed", reason=str(exc), **context))
        raise WorkspaceError("hook_failed", f"{name} hook could not start: {exc}") from exc
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_ms / 1000.0)
    except asyncio.TimeoutError:
        _kill_group(proc)
        await proc.wait()
        log.error(kv(action="hook", hook=name, outcome="timed_out", timeout_ms=timeout_ms, **context))
        raise WorkspaceError("hook_timeout", f"{name} hook timed out after {timeout_ms}ms")
    except asyncio.CancelledError:
        _kill_group(proc)
        raise
    text = (output or b"").decode("utf-8", "replace").strip()
    if len(text) > HOOK_OUTPUT_LOG_LIMIT:
        text = text[-HOOK_OUTPUT_LOG_LIMIT:]
    if proc.returncode != 0:
        log.error(kv(action="hook", hook=name, outcome="failed", exit_status=proc.returncode, output=text, **context))
        raise WorkspaceError("hook_failed", f"{name} hook exited with status {proc.returncode}")
    log.info(kv(action="hook", hook=name, outcome="completed", **context))
    if text:
        log.debug(kv(action="hook_output", hook=name, output=text, **context))


async def run_hook_best_effort(name: str, script: str | None, cwd: str, timeout_ms: int, *,
                               env: dict[str, str] | None = None, **context) -> None:
    if not script or not os.path.isdir(cwd):
        return
    try:
        await run_hook(name, script, cwd, timeout_ms, env=env, **context)
    except WorkspaceError:
        pass  # logged by run_hook; failure is ignored by contract


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


class WorkspaceManager:
    def __init__(self, root: str, hooks: HooksConfig):
        self.root = os.path.abspath(root)
        self.hooks = hooks

    def path_for(self, identifier: str) -> str:
        return os.path.join(self.root, workspace_key(identifier))

    async def create_for_issue(self, identifier: str, *, env: dict[str, str] | None = None, **context) -> Workspace:
        key = workspace_key(identifier)
        path = os.path.join(self.root, key)
        try:
            os.makedirs(self.root, exist_ok=True)
        except OSError as exc:
            raise WorkspaceError("workspace_root_unavailable", f"cannot create workspace root: {exc}") from exc
        created_now = False
        if os.path.lexists(path) and not os.path.isdir(path):
            # Policy: never delete a non-directory we did not create; fail the attempt.
            raise WorkspaceError("workspace_path_not_directory", f"{path} exists and is not a directory")
        if not os.path.isdir(path):
            try:
                os.mkdir(path)
                created_now = True
            except FileExistsError:
                created_now = False
            except OSError as exc:
                raise WorkspaceError("workspace_create_failed", f"cannot create {path}: {exc}") from exc
        real_path = ensure_inside_root(path, self.root)
        if created_now:
            log.info(kv(action="workspace_create", outcome="created", path=real_path, **context))
            try:
                await run_hook("after_create", self.hooks.after_create, real_path, self.hooks.timeout_ms, env=env, **context)
            except BaseException:
                # The directory is brand new: remove the partially prepared workspace.
                shutil.rmtree(real_path, ignore_errors=True)
                raise
        return Workspace(path=real_path, workspace_key=key, created_now=created_now)

    async def remove(self, identifier: str, *, env: dict[str, str] | None = None, **context) -> bool:
        path = self.path_for(identifier)
        if not os.path.lexists(path):
            return False
        try:
            real_path = ensure_inside_root(path, self.root)
        except WorkspaceError as exc:
            log.error(kv(action="workspace_remove", outcome="refused", path=path, reason=exc.message, **context))
            return False
        if os.path.isdir(real_path):
            await run_hook_best_effort("before_remove", self.hooks.before_remove, real_path, self.hooks.timeout_ms,
                                       env=env, **context)
        try:
            if os.path.isdir(path) and not os.path.islink(path):
                await asyncio.to_thread(shutil.rmtree, path)
            else:
                os.unlink(path)
        except OSError as exc:
            log.error(kv(action="workspace_remove", outcome="failed", path=path, reason=str(exc), **context))
            return False
        log.info(kv(action="workspace_remove", outcome="completed", path=path, **context))
        return True
