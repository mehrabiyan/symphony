"""Agent Client Protocol (ACP) runtime: drives any ACP agent, e.g. `opencode acp`.

Transport: newline-delimited JSON-RPC 2.0 over the agent subprocess stdio; stderr is diagnostics.
Flow per worker session: `initialize` -> `session/new` (with Symphony's tracker tools offered as a
stdio MCP server) -> optional model selection -> one `session/prompt` per turn, streaming
`session/update` notifications. Agent -> client requests are answered without ever waiting for a
human: permission requests follow `acp.permission_policy`, file-system and terminal requests are
declined (Symphony does not advertise those capabilities).

The session exposes the same surface as `codex.AppServerSession` (`start`, `run_turn`, `stop`,
events through `on_event`) and raises `CodexError` (the runner's agent error type) with codes
`agent_not_found`, `response_timeout`, `response_error`, `turn_timeout`, `turn_failed`,
`turn_cancelled`, `auth_required`, `model_unavailable`, `port_exit`, `invalid_workspace_cwd`.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import shlex
import shutil
import signal
import sys
import tempfile
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .codex import CodexError, EventCallback, ToolBinding, _ENV_NAME_OK, child_environment
from .config import AcpConfig
from .issue import Issue
from .logutil import kv
from .telemetry import lenient_usage
from .trackers.base import ToolResult
from .workspace import WorkspaceError, ensure_inside_root

log = logging.getLogger("symphony.acp")

PROTOCOL_VERSION = 1
MAX_LINE_BYTES = 10 * 1024 * 1024
_EXIT = object()
MCP_SERVER_NAME = "symphony"
QUIET_UPDATES = {"agent_message_chunk", "agent_thought_chunk", "user_message_chunk", "available_commands_update",
                 "current_mode_update", "config_option_update"}
_PACKAGE_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def label_model(config: AcpConfig, issue: Issue) -> tuple[str, str] | None:
    """A `model:<id>` label on the issue, if any: (model, label)."""
    prefix = config.model_label_prefix
    if prefix:
        for label in (label.strip().lower() for label in issue.labels):
            if label.startswith(prefix) and label[len(prefix):].strip():
                return label[len(prefix):].strip(), label
    return None


def select_model(config: AcpConfig, issue: Issue, sizing: Any = None) -> tuple[str | None, str]:
    """Model for this issue and why: a `model:<id>` label, then the AI sizing decision, then the first
    matching rule, then the default."""
    labels = [label.strip().lower() for label in issue.labels]
    override = label_model(config, issue)
    if override is not None:
        return override[0], f"label {override[1]}"
    if sizing is not None and getattr(sizing, "model", None):
        return sizing.model, f"AI sizing: {sizing.size}"
    for rule in config.model_rules:
        matched = next((label for label in rule.labels if label in labels), None)
        if matched is not None:
            return rule.model, f"rule for label {matched}"
    if config.model:
        return config.model, "default"
    return None, "agent default"


class McpToolServer:
    """Minimal MCP server (tools only) over Symphony's tracker tool binding."""

    def __init__(self, tools: ToolBinding, on_call):
        self.tools = tools
        self.on_call = on_call  # async (name, arguments) -> ToolResult

    async def handle(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        method = message.get("method")
        request_id = message.get("id")
        if request_id is None:
            return None  # notifications (e.g. notifications/initialized) need no answer
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "initialize":
            version = params.get("protocolVersion") if isinstance(params.get("protocolVersion"), str) else "2025-06-18"
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": MCP_SERVER_NAME, "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": spec["name"],
                        "description": spec.get("description", ""),
                        "inputSchema": spec.get("inputSchema") or {"type": "object", "properties": {}},
                    }
                    for spec in self.tools.specs
                    if isinstance(spec, dict) and isinstance(spec.get("name"), str)
                ]
            }
        elif method == "tools/call":
            name = params.get("name")
            outcome: ToolResult = await self.on_call(name, params.get("arguments"))
            result = {"content": [{"type": "text", "text": outcome.text()}], "isError": not outcome.success}
        else:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"unsupported method {method}"}}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


class AcpSession:
    def __init__(
        self,
        config: AcpConfig,
        workspace_path: str,
        workspace_root: str,
        tools: ToolBinding,
        on_event: EventCallback,
        *,
        issue: Issue,
        sizing: Any = None,
        session_log_path: str | None = None,
        log_context: dict[str, Any] | None = None,
    ):
        self.sizing = sizing
        self.config = config
        self.workspace_path = workspace_path
        self.workspace_root = workspace_root
        self.tools = tools
        self.on_event = on_event
        self.issue = issue
        self.session_log_path = session_log_path
        self.ctx = log_context or {}
        self.proc: asyncio.subprocess.Process | None = None
        self.pid: str | None = None
        self.session_id: str | None = None
        self.model: str | None = None
        self._ids = itertools.count(1)
        self._pending: dict[Any, asyncio.Future] = {}
        self._inbox: asyncio.Queue = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._log_handle = None
        self._exit_status: int | None = None
        self._turns = 0
        self._usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        self._message_parts: list[str] = []
        self._tool_titles: dict[str, str] = {}
        self._socket_dir: str | None = None
        self._socket_server: asyncio.AbstractServer | None = None
        self._mcp = McpToolServer(tools, self._call_tool)

    # ------------------------------------------------------------------ events

    def _emit(self, event: str, **fields: Any) -> None:
        message = {"event": event, "timestamp": datetime.now(timezone.utc), "codex_app_server_pid": self.pid}
        message.update(fields)
        try:
            self.on_event(message)
        except Exception:  # observability must never break the session
            log.exception(kv(action="emit_event", outcome="failed", event=event, **self.ctx))

    def _raw_log(self, direction: str, line: str) -> None:
        if self._log_handle is None:
            return
        try:
            self._log_handle.write(f"{datetime.now(timezone.utc).isoformat()} {direction} {line.rstrip()}\n")
            self._log_handle.flush()
        except OSError:
            self._log_handle = None

    def _fail_startup(self, code: str, reason: Any) -> CodexError:
        self._emit("startup_failed", reason=str(reason), error_code=code)
        return CodexError(code, reason)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> str:
        """Launch the agent, create a session, choose the model. Returns the ACP session id."""
        try:
            cwd = ensure_inside_root(self.workspace_path, self.workspace_root)
        except WorkspaceError as exc:
            raise self._fail_startup("invalid_workspace_cwd", exc.message) from exc
        if not os.path.isdir(cwd):
            raise self._fail_startup("invalid_workspace_cwd", f"workspace does not exist: {cwd}")
        self.workspace_path = cwd
        if shutil.which("bash") is None:
            raise self._fail_startup("agent_not_found", "bash not found on PATH")
        if self.session_log_path:
            try:
                os.makedirs(os.path.dirname(self.session_log_path), exist_ok=True)
                self._log_handle = open(self.session_log_path, "a", encoding="utf-8")
            except OSError as exc:
                log.warning(kv(action="open_session_log", outcome="failed", reason=str(exc), **self.ctx))

        secret_names = [n for n in self.tools.secret_environment_names if _ENV_NAME_OK.match(n)]
        command = self.config.command
        if secret_names:
            command = f"unset {' '.join(shlex.quote(n) for n in secret_names)}\n{command}"
        try:
            self.proc = await asyncio.create_subprocess_exec(
                "bash", "-lc", command,
                cwd=cwd,
                env=child_environment(secret_names),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=MAX_LINE_BYTES,
                start_new_session=True,
            )
        except OSError as exc:
            raise self._fail_startup("agent_not_found", str(exc)) from exc
        self.pid = str(self.proc.pid)
        self._tasks.append(asyncio.create_task(self._read_stdout()))
        self._tasks.append(asyncio.create_task(self._read_stderr()))
        log.info(kv(action="agent_launch", outcome="started", runtime="acp", pid=self.pid, cwd=cwd, **self.ctx))

        try:
            init = await self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                    "clientInfo": {"name": "symphony", "title": "Symphony Orchestrator", "version": __version__},
                },
            )
            if not isinstance(init, dict) or not isinstance(init.get("protocolVersion"), int):
                raise CodexError("response_error", {"invalid_initialize_payload": init})
            mcp_servers = await self._mcp_servers()
            created = await self._request("session/new", {"cwd": cwd, "mcpServers": mcp_servers})
            if not isinstance(created, dict) or not isinstance(created.get("sessionId"), str):
                raise CodexError("response_error", {"invalid_session_payload": created})
            self.session_id = created["sessionId"]
            model, why = select_model(self.config, self.issue, self.sizing)
            if model is not None:
                await self._select_model(model, created)
                self.model = model
            else:
                self.model = _current_model(created)
            self._emit("notification", method="session/model", message=f"model: {self.model or 'agent default'} ({why})",
                       model=self.model)
            log.info(kv(action="agent_session", outcome="started", runtime="acp", session=self.session_id,
                        model=self.model or "default", model_reason=why, **self.ctx))
            return self.session_id
        except CodexError as exc:
            code = exc.code
            if code == "port_exit" and exc.detail == 127:
                code = "agent_not_found"
            self._emit("startup_failed", reason=str(exc.detail), error_code=code)
            await self.stop()
            raise CodexError(code, exc.detail) from exc

    async def stop(self) -> None:
        proc = self.proc
        if proc is not None and proc.returncode is None:
            if self.session_id is not None:
                try:
                    self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": self.session_id}})
                    await asyncio.wait_for(proc.stdin.drain(), timeout=1.0)
                except (CodexError, ConnectionError, asyncio.TimeoutError):
                    pass
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass
            try:  # give the agent a moment to exit on its own after cancel + EOF
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            if proc.returncode is None:
                _signal_group(proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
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
        if self._socket_server is not None:
            self._socket_server.close()
            self._socket_server = None
        if self._socket_dir is not None:
            shutil.rmtree(self._socket_dir, ignore_errors=True)
            self._socket_dir = None
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None

    # ------------------------------------------------------------------ tools (MCP over a private socket)

    async def _mcp_servers(self) -> list[dict[str, Any]]:
        if not self.tools.specs:
            return []
        # A private 0700 directory outside the workspace; the agent only gets the bridge command.
        self._socket_dir = tempfile.mkdtemp(prefix="symphony-mcp-")
        path = os.path.join(self._socket_dir, "tools.sock")
        self._socket_server = await asyncio.start_unix_server(self._serve_mcp, path=path, limit=MAX_LINE_BYTES)
        return [{
            "name": MCP_SERVER_NAME,
            "command": sys.executable,
            "args": ["-m", "symphony.mcp_bridge", path],
            "env": [{"name": "PYTHONPATH", "value": _PACKAGE_PARENT}],
        }]

    async def _serve_mcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                raw = await reader.readline()
                if not raw:
                    return
                try:
                    message = json.loads(raw)
                except ValueError:
                    response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
                else:
                    response = await self._mcp.handle(message)
                if response is not None:
                    writer.write(json.dumps(response, default=str).encode("utf-8") + b"\n")
                    await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            return
        finally:
            writer.close()

    async def _call_tool(self, name: Any, arguments: Any) -> ToolResult:
        supported = sorted(spec.get("name") for spec in self.tools.specs if isinstance(spec, dict) and spec.get("name"))
        if not isinstance(name, str) or name not in supported or self.tools.execute is None:
            result = ToolResult(False, {"error": {"message": f"Unsupported tool: {name!r}.", "supportedTools": supported}})
            event = "unsupported_tool_call"
        else:
            try:
                result = await self.tools.execute(name, arguments, self.issue)
            except Exception as exc:  # tool failures are results, never session crashes
                result = ToolResult(False, {"error": {"message": f"{type(exc).__name__}: {exc}"}})
            event = "tool_call_completed" if result.success else "tool_call_failed"
        self._emit(event, method="tools/call", tool=name, message=f"{event.replace('_', ' ')}: {name}")
        return result

    # ------------------------------------------------------------------ model

    async def _select_model(self, model: str, created: dict[str, Any]) -> None:
        option = _model_option(created.get("configOptions"))
        if option is not None:
            values = _option_values(option)
            chosen = next((v for v in values if v == model), None) or next(
                (v for v in values if v.lower() == model.lower()), None)
            if chosen is None:
                raise CodexError("model_unavailable", f"model {model!r} is not offered by the agent; "
                                                      f"available: {', '.join(values[:25])}")
            await self._request("session/set_config_option",
                                {"sessionId": self.session_id, "configId": option["id"], "value": chosen})
            return
        models = created.get("models")
        if isinstance(models, dict) and isinstance(models.get("availableModels"), list):
            ids = [m.get("modelId") for m in models["availableModels"] if isinstance(m, dict) and isinstance(m.get("modelId"), str)]
            chosen = next((v for v in ids if v == model), None) or next((v for v in ids if v.lower() == model.lower()), None)
            if chosen is None:
                raise CodexError("model_unavailable", f"model {model!r} is not offered by the agent; "
                                                      f"available: {', '.join(ids[:25])}")
            await self._request("session/set_model", {"sessionId": self.session_id, "modelId": chosen})
            return
        raise CodexError("model_unavailable", f"the agent does not support choosing a model (wanted {model!r})")

    # ------------------------------------------------------------------ transport

    def _send(self, message: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None or self.proc.stdin.is_closing():
            raise CodexError("port_exit", "agent stdin is closed")
        line = json.dumps(message, separators=(",", ":"), default=str)
        self._raw_log(">>", line)
        self.proc.stdin.write(line.encode("utf-8") + b"\n")

    def _respond(self, request_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            message["error"] = error
        else:
            message["result"] = result
        try:
            self._send(message)
        except CodexError:
            pass

    def _start_request(self, method: str, params: dict[str, Any]) -> asyncio.Future:
        request_id = next(self._ids)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        future.add_done_callback(lambda _f, rid=request_id: self._pending.pop(rid, None))
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        return future

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        future = self._start_request(method, params)
        try:
            await self.proc.stdin.drain()
        except (ConnectionError, BrokenPipeError) as exc:
            raise CodexError("port_exit", self._exit_status) from exc
        deadline = asyncio.get_running_loop().time() + self.config.read_timeout_ms / 1000.0
        # Agent requests/notifications may arrive while we wait (e.g. during session/new): serve them.
        while not future.done():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                future.cancel()
                raise CodexError("response_timeout", f"{method} timed out after {self.config.read_timeout_ms}ms")
            message = await self._next_message(future, remaining)
            if message is not None:
                await self._dispatch(message)
        return future.result()

    async def _next_message(self, future: asyncio.Future, timeout: float) -> Any:
        """Next inbox message, or None when `future` resolves first. Raises port_exit on agent exit."""
        if not self._inbox.empty():
            message = self._inbox.get_nowait()
        else:
            getter = asyncio.ensure_future(self._inbox.get())
            done, _ = await asyncio.wait({future, getter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if getter in done:
                message = getter.result()
            else:
                getter.cancel()
                return None
        if message is _EXIT:
            if not future.done():
                future.set_exception(CodexError("port_exit", self._exit_status))
            self._inbox.put_nowait(_EXIT)  # keep the exit visible to later waits
            return None
        return message

    async def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        while True:
            try:
                raw = await self.proc.stdout.readline()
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
                log.debug(kv(action="agent_stdout", output=line[:1000], **self.ctx))
                continue
            if not isinstance(message, dict):
                self._emit("malformed", raw=line[:1000])
                continue
            if "method" not in message and "id" in message and ("result" in message or "error" in message):
                future = self._pending.get(message["id"])
                if future is not None and not future.done():
                    if "error" in message:
                        future.set_exception(_response_error(message["error"]))
                    else:
                        future.set_result(message.get("result"))
                continue
            await self._inbox.put(message)
        self._exit_status = await self.proc.wait()
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(CodexError("port_exit", self._exit_status))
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
            level = logging.WARNING if any(w in lowered for w in ("error", "panic", "fatal")) else logging.DEBUG
            log.log(level, kv(action="agent_stderr", output=text[:1000], **self.ctx))

    # ------------------------------------------------------------------ turns

    async def run_turn(self, prompt: str, issue: Issue) -> dict[str, Any]:
        if self.session_id is None:
            raise CodexError("response_error", "session not started")
        self.issue = issue
        self._turns += 1
        turn_id = str(self._turns)
        session_id = f"{self.session_id}-{turn_id}"
        self._message_parts = []
        try:
            future = self._start_request(
                "session/prompt", {"sessionId": self.session_id, "prompt": [{"type": "text", "text": prompt}]}
            )
        except CodexError as exc:
            self._emit("startup_failed", reason=str(exc.detail), error_code=exc.code)
            raise
        log.info(kv(action="agent_turn", outcome="started", runtime="acp", session_id=session_id, **self.ctx))
        self._emit("session_started", session_id=session_id, thread_id=self.session_id, turn_id=turn_id,
                   message=f"turn {turn_id} started (model {self.model or 'agent default'})")
        timeout_s = self.config.turn_timeout_ms / 1000.0
        try:
            while not future.done():
                message = await self._next_message(future, timeout_s)
                if message is None and not future.done():
                    future.cancel()
                    raise CodexError("turn_timeout", f"no agent output for {self.config.turn_timeout_ms}ms")
                if message is not None:
                    await self._dispatch(message)
            while not self._inbox.empty():  # updates that raced the response
                message = self._inbox.get_nowait()
                if message is _EXIT:
                    self._inbox.put_nowait(_EXIT)
                    break
                await self._dispatch(message)
            result = future.result()
        except CodexError as exc:
            log.warning(kv(action="agent_turn", outcome="failed", session_id=session_id, reason=exc.code, **self.ctx))
            event = "turn_failed" if exc.code in ("turn_failed", "auth_required", "response_error") else "turn_ended_with_error"
            self._emit(event, session_id=session_id, reason=exc.code, message=_short(exc.detail))
            if exc.code == "response_error":
                raise CodexError("turn_failed", exc.detail) from exc
            raise
        stop_reason = result.get("stopReason") if isinstance(result, dict) else None
        usage = self._add_usage(result.get("usage") if isinstance(result, dict) else None)
        reply = "".join(self._message_parts).strip()
        if stop_reason == "cancelled":
            self._emit("turn_cancelled", session_id=session_id, message="turn cancelled", usage=usage)
            raise CodexError("turn_cancelled", "agent cancelled the turn")
        if stop_reason == "refusal":
            self._emit("turn_failed", session_id=session_id, message="agent refused the request", usage=usage)
            raise CodexError("turn_failed", "agent refused the request")
        self._emit("turn_completed", session_id=session_id, usage=usage, stop_reason=stop_reason,
                   message=f"turn completed ({stop_reason or 'end_turn'})" + (f": {_short(reply, 300)}" if reply else ""))
        log.info(kv(action="agent_turn", outcome="completed", session_id=session_id, stop_reason=stop_reason, **self.ctx))
        return {"session_id": session_id, "thread_id": self.session_id, "turn_id": turn_id, "stop_reason": stop_reason}

    def _add_usage(self, raw: Any) -> dict[str, int] | None:
        """ACP reports per-turn usage; Symphony accounts absolute totals, so accumulate per session."""
        usage = lenient_usage(raw)
        if usage is None:
            return None
        for key in self._usage:
            self._usage[key] += usage[key]
        return dict(self._usage)

    async def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if not isinstance(method, str):
            self._emit("other_message", payload=message)
            return
        if "id" in message:
            await self._handle_agent_request(message["id"], method, params)
            return
        if method == "session/update":
            self._on_update(params.get("update") if isinstance(params.get("update"), dict) else {})
            return
        self._emit("notification", method=method, payload=params, message=method, quiet=True)

    def _on_update(self, update: dict[str, Any]) -> None:
        kind = update.get("sessionUpdate")
        kind = kind if isinstance(kind, str) else "unknown"
        message = None
        if kind == "agent_message_chunk":
            text = _content_text(update.get("content"))
            if text:
                self._message_parts.append(text)
        elif kind == "tool_call":
            call_id = update.get("toolCallId")
            title = update.get("title") if isinstance(update.get("title"), str) else (update.get("kind") or "tool")
            if isinstance(call_id, str):
                self._tool_titles[call_id] = title
            message = f"tool: {title}"
        elif kind == "tool_call_update":
            status = update.get("status")
            if status in ("completed", "failed"):
                call_id = update.get("toolCallId")
                title = update.get("title") or self._tool_titles.get(call_id if isinstance(call_id, str) else "", "tool")
                message = f"tool {status}: {title}"
        elif kind == "plan":
            entries = update.get("entries") if isinstance(update.get("entries"), list) else []
            done = sum(1 for e in entries if isinstance(e, dict) and e.get("status") == "completed")
            message = f"plan: {done}/{len(entries)} steps done"
        quiet = message is None or kind in QUIET_UPDATES
        self._emit("notification", method=f"session/update/{kind}", payload=update,
                   message=message or kind, quiet=quiet)

    async def _handle_agent_request(self, request_id: Any, method: str, params: dict[str, Any]) -> None:
        if method == "session/request_permission":
            options = [o for o in params.get("options") or [] if isinstance(o, dict) and isinstance(o.get("optionId"), str)]
            tool = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            title = tool.get("title") or tool.get("kind") or "action"
            if self.config.permission_policy == "allow":
                order = ("allow_always", "allow_once")
                event = "approval_auto_approved"
            else:
                order = ("reject_once", "reject_always")
                event = "approval_rejected"
            choice = next((o for kind in order for o in options if o.get("kind") == kind), None)
            if choice is None:
                self._respond(request_id, {"outcome": {"outcome": "cancelled"}})
                self._emit("approval_rejected", method=method, message=f"no usable permission option for {title}")
                return
            self._respond(request_id, {"outcome": {"outcome": "selected", "optionId": choice["optionId"]}})
            self._emit(event, method=method, decision=choice.get("kind"),
                       message=f"{'allowed' if event == 'approval_auto_approved' else 'rejected'}: {title}")
            return
        # fs/*, terminal/* and anything else: not advertised, never block the session.
        self._respond(request_id, error={"code": -32601, "message": f"Symphony does not support {method}"})
        self._emit("other_message", method=method, message=f"rejected unsupported request {method}")


# ---------------------------------------------------------------- helpers


def _response_error(error: Any) -> CodexError:
    text = json.dumps(error, default=str) if not isinstance(error, str) else error
    if "authentication required" in text.lower() or "auth_required" in text.lower():
        message = error.get("message") if isinstance(error, dict) else text
        return CodexError("auth_required", f"agent has no working provider login: {message}")
    return CodexError("response_error", error)


def _model_option(options: Any) -> dict[str, Any] | None:
    if not isinstance(options, list):
        return None
    for option in options:
        if isinstance(option, dict) and isinstance(option.get("id"), str) and (
            option.get("category") == "model" or option.get("id") == "model"
        ):
            return option
    return None


def _option_values(option: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for entry in option.get("options") or []:
        if not isinstance(entry, dict):
            continue
        if isinstance(entry.get("value"), str):
            values.append(entry["value"])
        for nested in entry.get("options") or []:  # grouped options
            if isinstance(nested, dict) and isinstance(nested.get("value"), str):
                values.append(nested["value"])
    return values


def _current_model(created: dict[str, Any]) -> str | None:
    option = _model_option(created.get("configOptions"))
    if option is not None and isinstance(option.get("currentValue"), str):
        return option["currentValue"]
    models = created.get("models")
    if isinstance(models, dict) and isinstance(models.get("currentModelId"), str):
        return models["currentModelId"]
    return None


def _content_text(content: Any) -> str:
    if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
        return content["text"]
    return ""


def _short(value: Any, limit: int = 500) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except ProcessLookupError:
            pass
