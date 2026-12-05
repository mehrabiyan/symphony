"""Codex app-server client (SPEC section 10).

Transport: newline-delimited JSON-RPC messages over the subprocess stdio (the Codex
app-server wire format omits the `"jsonrpc": "2.0"` member). stderr is drained separately
as diagnostics and never parsed as protocol.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import shlex
import shutil
import signal
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from . import __version__
from .config import CodexConfig
from .issue import Issue
from .logutil import kv
from .telemetry import extract_absolute_usage, extract_rate_limits, summarize
from .trackers.base import ToolResult
from .workspace import WorkspaceError, ensure_inside_root

log = logging.getLogger("symphony.codex")

MAX_LINE_BYTES = 10 * 1024 * 1024
_EXIT = object()
_ENV_NAME_OK = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

INPUT_REQUIRED_METHODS = {
    "turn/input_required",
    "turn/needs_input",
    "turn/need_input",
    "turn/request_input",
    "turn/request_response",
    "turn/provide_input",
    "turn/approval_required",
}
QUIET_METHODS_PREFIXES = ("item/agentMessage/delta", "item/reasoning/", "item/commandExecution/outputDelta")


class CodexError(Exception):
    def __init__(self, code: str, detail: Any = None):
        super().__init__(f"{code}: {detail}" if detail is not None else code)
        self.code = code
        self.detail = detail


@dataclass
class ToolBinding:
    """Tool specs + executor bound to one tracker adapter snapshot for a whole session."""

    specs: list[dict[str, Any]] = field(default_factory=list)
    secret_environment_names: list[str] = field(default_factory=list)
    execute: Callable[[str, Any, Issue], Awaitable[ToolResult]] | None = None


EventCallback = Callable[[dict[str, Any]], None]


def child_environment(secret_names: list[str]) -> dict[str, str]:
    env = dict(os.environ)
    for name in secret_names:
        env.pop(name, None)
    return env


class AppServerSession:
    def __init__(
        self,
        config: CodexConfig,
        workspace_path: str,
        workspace_root: str,
        tools: ToolBinding,
        on_event: EventCallback,
        *,
        session_log_path: str | None = None,
        log_context: dict[str, Any] | None = None,
    ):
        self.config = config
        self.workspace_path = workspace_path
        self.workspace_root = workspace_root
        self.tools = tools
        self.on_event = on_event
        self.session_log_path = session_log_path
        self.ctx = log_context or {}
        self.proc: asyncio.subprocess.Process | None = None
        self.pid: str | None = None
        self.thread_id: str | None = None
        self._ids = itertools.count(1)
        self._pending: dict[Any, asyncio.Future] = {}
        self._inbox: asyncio.Queue = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._log_handle = None
        self._exit_status: int | None = None

    # ------------------------------------------------------------------ events

    def _emit(self, event: str, **fields: Any) -> None:
        message = {
            "event": event,
            "timestamp": datetime.now(timezone.utc),
            "codex_app_server_pid": self.pid,
        }
        message.update(fields)
        try:
            self.on_event(message)
        except Exception:  # observability must never break the session
            log.exception(kv(action="emit_event", outcome="failed", event=event, **self.ctx))

    def _raw_log(self, direction: str, line: str) -> None:
        if self._log_handle is None:
            return
        try:
            stamp = datetime.now(timezone.utc).isoformat()
            self._log_handle.write(f"{stamp} {direction} {line.rstrip()}\n")
            self._log_handle.flush()
        except OSError:
            self._log_handle = None

    # ------------------------------------------------------------------ process

    async def start(self) -> str:
        """Launch app-server, initialize, start a thread. Returns thread_id."""
        try:
            cwd = ensure_inside_root(self.workspace_path, self.workspace_root)
        except WorkspaceError as exc:
            self._emit("startup_failed", reason=exc.message, error_code="invalid_workspace_cwd")
            raise CodexError("invalid_workspace_cwd", exc.message) from exc
        if not os.path.isdir(cwd):
            self._emit("startup_failed", reason="workspace missing", error_code="invalid_workspace_cwd")
            raise CodexError("invalid_workspace_cwd", f"workspace does not exist: {cwd}")
        self.workspace_path = cwd
        if shutil.which("bash") is None:
            self._emit("startup_failed", reason="bash not found", error_code="codex_not_found")
            raise CodexError("codex_not_found", "bash not found on PATH")

        if self.session_log_path:
            try:
                os.makedirs(os.path.dirname(self.session_log_path), exist_ok=True)
                self._log_handle = open(self.session_log_path, "a", encoding="utf-8")
            except OSError as exc:
                log.warning(kv(action="open_session_log", outcome="failed", reason=str(exc), **self.ctx))

        secret_names = [n for n in self.tools.secret_environment_names if _ENV_NAME_OK.match(n)]
        command = self.config.command
        if secret_names:
            # Login shells may re-export secrets from profiles; unset them again before launch.
            command = f"unset {' '.join(shlex.quote(n) for n in secret_names)}\n{command}"
        try:
            self.proc = await asyncio.create_subprocess_exec(
                "bash",
                "-lc",
                command,
                cwd=cwd,
                env=child_environment(secret_names),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_LINE_BYTES,
                start_new_session=True,
            )
        except OSError as exc:
            self._emit("startup_failed", reason=str(exc), error_code="codex_not_found")
            raise CodexError("codex_not_found", str(exc)) from exc
        self.pid = str(self.proc.pid)
        self._tasks.append(asyncio.create_task(self._read_stdout()))
        self._tasks.append(asyncio.create_task(self._read_stderr()))
        log.info(kv(action="codex_launch", outcome="started", pid=self.pid, cwd=cwd, **self.ctx))

        try:
            await self._request(
                "initialize",
                {
                    "clientInfo": {"name": "symphony", "title": "Symphony Orchestrator", "version": __version__},
                    "capabilities": {"experimentalApi": True},
                },
            )
            self._notify("initialized", {})
            params: dict[str, Any] = {
                "cwd": cwd,
                "approvalPolicy": self.config.approval_policy,
                "sandbox": self.config.thread_sandbox,
            }
            if self.tools.specs:
                params["dynamicTools"] = self.tools.specs
            result = await self._request("thread/start", params)
            thread = result.get("thread") if isinstance(result, dict) else None
            if not isinstance(thread, dict) or not isinstance(thread.get("id"), str):
                raise CodexError("response_error", {"invalid_thread_payload": result})
            self.thread_id = thread["id"]
            return self.thread_id
        except CodexError as exc:
            code = exc.code
            if code == "port_exit" and exc.detail == 127:
                code = "codex_not_found"
            self._emit("startup_failed", reason=str(exc.detail), error_code=code)
            await self.stop()
            raise CodexError(code, exc.detail) from exc

    async def stop(self) -> None:
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass
            _signal_group(proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                _signal_group(proc, signal.SIGKILL)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CodexError("port_exit", "session stopped"))
        self._pending.clear()
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None

    # ------------------------------------------------------------------ transport

    def _send(self, message: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None or self.proc.stdin.is_closing():
            raise CodexError("port_exit", "app-server stdin is closed")
        line = json.dumps(message, separators=(",", ":"), default=str)
        self._raw_log(">>", line)
        self.proc.stdin.write(line.encode("utf-8") + b"\n")

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"method": method, "params": params})

    def _respond(self, request_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"id": request_id}
        if error is not None:
            message["error"] = error
        else:
            message["result"] = result
        try:
            self._send(message)
        except CodexError:
            pass  # the turn loop will observe the exit

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        request_id = next(self._ids)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            self._send({"method": method, "id": request_id, "params": params})
            try:
                await self.proc.stdin.drain()
            except (ConnectionError, BrokenPipeError) as exc:
                raise CodexError("port_exit", self._exit_status) from exc
            try:
                return await asyncio.wait_for(future, timeout=self.config.read_timeout_ms / 1000.0)
            except asyncio.TimeoutError as exc:
                raise CodexError("response_timeout", f"{method} timed out after {self.config.read_timeout_ms}ms") from exc
        finally:
            self._pending.pop(request_id, None)

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        reader = self.proc.stdout
        while True:
            try:
                raw = await reader.readline()
            except ValueError:
                self._emit("malformed", reason=f"protocol line exceeded {MAX_LINE_BYTES} bytes")
                continue
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            self._raw_log("<<", line)
            try:
                message = json.loads(line)
            except ValueError:
                if line.lstrip().startswith("{"):
                    self._emit("malformed", raw=line[:1000])
                else:
                    log.debug(kv(action="codex_stdout", output=line[:1000], **self.ctx))
                continue
            if not isinstance(message, dict):
                self._emit("malformed", raw=line[:1000])
                continue
            if "method" not in message and "id" in message and ("result" in message or "error" in message):
                future = self._pending.get(message["id"])
                if future is not None and not future.done():
                    if "error" in message:
                        future.set_exception(CodexError("response_error", message["error"]))
                    else:
                        future.set_result(message.get("result"))
                else:
                    self._emit("other_message", payload=message)
                continue
            await self._inbox.put(message)
        status = await self.proc.wait()
        self._exit_status = status
        for future in self._pending.values():
            if not future.done():
                future.set_exception(CodexError("port_exit", status))
        await self._inbox.put(_EXIT)

    async def _read_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            try:
                raw = await self.proc.stderr.readline()
            except ValueError:
                continue
            if not raw:
                return
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            self._raw_log("!!", text)
            lowered = text.lower()
            level = logging.WARNING if any(w in lowered for w in ("error", "warn", "panic", "fatal")) else logging.DEBUG
            log.log(level, kv(action="codex_stderr", output=text[:1000], **self.ctx))

    # ------------------------------------------------------------------ turns

    async def run_turn(self, prompt: str, issue: Issue) -> dict[str, Any]:
        if self.thread_id is None:
            raise CodexError("response_error", "session not started")
        try:
            result = await self._request(
                "turn/start",
                {
                    "threadId": self.thread_id,
                    "input": [{"type": "text", "text": prompt}],
                    "cwd": self.workspace_path,
                    "title": f"{issue.identifier}: {issue.title}",
                    "approvalPolicy": self.config.approval_policy,
                    "sandboxPolicy": self.config.turn_sandbox_policy_for(self.workspace_path),
                },
            )
        except CodexError as exc:
            self._emit("startup_failed", reason=str(exc.detail), error_code=exc.code)
            raise
        turn = result.get("turn") if isinstance(result, dict) else None
        if not isinstance(turn, dict) or not isinstance(turn.get("id"), str):
            self._emit("startup_failed", reason="invalid turn payload", error_code="response_error")
            raise CodexError("response_error", {"invalid_turn_payload": result})
        turn_id = turn["id"]
        session_id = f"{self.thread_id}-{turn_id}"
        log.info(kv(action="codex_turn", outcome="started", session_id=session_id, **self.ctx))
        self._emit("session_started", session_id=session_id, thread_id=self.thread_id, turn_id=turn_id)
        try:
            await self._await_turn(turn_id, issue)
        except CodexError as exc:
            log.warning(kv(action="codex_turn", outcome="failed", session_id=session_id, reason=exc.code, **self.ctx))
            self._emit("turn_ended_with_error", session_id=session_id, reason=exc.code, detail=_short(exc.detail))
            raise
        log.info(kv(action="codex_turn", outcome="completed", session_id=session_id, **self.ctx))
        return {"session_id": session_id, "thread_id": self.thread_id, "turn_id": turn_id}

    async def _await_turn(self, turn_id: str, issue: Issue) -> None:
        timeout_s = self.config.turn_timeout_ms / 1000.0
        while True:
            try:
                message = await asyncio.wait_for(self._inbox.get(), timeout=timeout_s)
            except asyncio.TimeoutError as exc:
                raise CodexError("turn_timeout", f"no app-server output for {self.config.turn_timeout_ms}ms") from exc
            if message is _EXIT:
                raise CodexError("port_exit", self._exit_status)
            method = message.get("method")
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            if not isinstance(method, str):
                self._emit("other_message", payload=message)
                continue
            if "id" in message:
                await self._handle_server_request(message["id"], method, params, issue)
                continue
            if method == "turn/completed":
                turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                if turn.get("id") not in (None, turn_id):
                    self._notification(method, params)
                    continue
                status = turn.get("status") or "completed"
                if status == "failed":
                    self._emit("turn_failed", method=method, payload=params, message=_turn_error(turn))
                    raise CodexError("turn_failed", _turn_error(turn))
                if status == "interrupted":
                    self._emit("turn_cancelled", method=method, payload=params, message="turn interrupted")
                    raise CodexError("turn_cancelled", "turn interrupted")
                self._emit("turn_completed", method=method, payload=params, message="turn completed",
                           usage=extract_absolute_usage(method, params))
                return
            if method == "turn/failed":
                self._emit("turn_failed", method=method, payload=params, message=_short(params))
                raise CodexError("turn_failed", params)
            if method == "turn/cancelled":
                self._emit("turn_cancelled", method=method, payload=params, message="turn cancelled")
                raise CodexError("turn_cancelled", params)
            if method in INPUT_REQUIRED_METHODS or _needs_input(params):
                self._emit("turn_input_required", method=method, payload=params, message="user input required")
                raise CodexError("turn_input_required", method)
            self._notification(method, params)

    def _notification(self, method: str, params: dict[str, Any]) -> None:
        self._emit(
            "notification",
            method=method,
            payload=params,
            message=summarize(method, params),
            usage=extract_absolute_usage(method, params),
            rate_limits=extract_rate_limits(method, params),
            quiet=method.startswith(QUIET_METHODS_PREFIXES),
        )

    async def _handle_server_request(self, request_id: Any, method: str, params: dict[str, Any], issue: Issue) -> None:
        auto = self.config.auto_approve_requests
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                      "execCommandApproval", "applyPatchApproval"):
            if not auto:
                self._emit("approval_required", method=method, payload=params, message=f"approval required: {method}")
                self._respond(request_id, {"decision": "decline" if method.startswith("item/") else "denied"})
                raise CodexError("approval_required", method)
            decision = "acceptForSession" if method.startswith("item/") else "approved_for_session"
            self._respond(request_id, {"decision": decision})
            self._emit("approval_auto_approved", method=method, payload=params, decision=decision,
                       message=f"auto-approved {method}")
            return
        if method == "item/tool/call":
            await self._handle_tool_call(request_id, params, issue)
            return
        if method == "item/tool/requestUserInput":
            answers = _auto_approval_answers(params) if auto else None
            if answers is not None:
                self._respond(request_id, {"answers": answers})
                self._emit("approval_auto_approved", method=method, payload=params, message="auto-approved tool approval prompt")
                return
            self._emit("turn_input_required", method=method, payload=params, message="user input required")
            raise CodexError("turn_input_required", method)
        if method == "mcpServer/elicitation/request" or method in INPUT_REQUIRED_METHODS:
            self._emit("turn_input_required", method=method, payload=params, message="user input required")
            raise CodexError("turn_input_required", method)
        # Unknown server->client request: answer with an error so the session never stalls.
        self._respond(request_id, error={"code": -32601, "message": f"Symphony does not support {method}"})
        self._emit("other_message", method=method, payload=params, message=f"rejected unsupported request {method}")

    async def _handle_tool_call(self, request_id: Any, params: dict[str, Any], issue: Issue) -> None:
        name = params.get("tool") or params.get("name")
        name = name.strip() if isinstance(name, str) and name.strip() else None
        arguments = params.get("arguments")
        supported = {spec.get("name") for spec in self.tools.specs}
        if name is None or name not in supported or self.tools.execute is None:
            result = ToolResult(False, {"error": {"message": f"Unsupported dynamic tool: {name!r}.",
                                                  "supportedTools": sorted(s for s in supported if s)}})
            event = "unsupported_tool_call"
        else:
            try:
                result = await self.tools.execute(name, arguments, issue)
            except Exception as exc:  # tool failures are results, never session crashes
                result = ToolResult(False, {"error": {"message": f"{type(exc).__name__}: {exc}"}})
            event = "tool_call_completed" if result.success else "tool_call_failed"
        self._respond(request_id, {"contentItems": [{"type": "inputText", "text": result.text()}], "success": result.success})
        self._emit(event, method="item/tool/call", tool=name, message=f"{event.replace('_', ' ')}: {name}")


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            pass


def _needs_input(params: Any) -> bool:
    if not isinstance(params, dict):
        return False
    for key in ("requiresInput", "needsInput", "input_required", "inputRequired"):
        if params.get(key) is True:
            return True
    return params.get("type") in ("input_required", "needs_input")


def _auto_approval_answers(params: dict[str, Any]) -> dict[str, Any] | None:
    questions = params.get("questions")
    if not isinstance(questions, list) or not questions:
        return None
    answers: dict[str, Any] = {}
    for question in questions:
        if not isinstance(question, dict):
            return None
        qid = question.get("id")
        options = question.get("options")
        if not isinstance(qid, str) or not qid.startswith("mcp_tool_call_approval_") or not isinstance(options, list):
            return None
        labels = [o.get("label") for o in options if isinstance(o, dict) and isinstance(o.get("label"), str)]
        choice = next((l for l in labels if l == "Approve this Session"), None) or next(
            (l for l in labels if l == "Approve Once"), None
        ) or next((l for l in labels if l.strip().lower().startswith(("approve", "allow"))), None)
        if choice is None:
            return None
        answers[qid] = {"answers": [choice]}
    return answers


def _turn_error(turn: dict[str, Any]) -> str:
    error = turn.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or error)[:500]
    return str(error or "turn failed")[:500]


def _short(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str) if value is not None else ""
    return text[:500]
