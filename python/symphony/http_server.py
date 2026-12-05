"""OPTIONAL HTTP server extension: dashboard + JSON API (SPEC 13.7).

Observability/control only: nothing here is required for orchestrator correctness.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.parse
from datetime import datetime, timezone
from importlib import resources
from typing import Any

from .logutil import kv

log = logging.getLogger("symphony.http")

MAX_BODY_BYTES = 1024 * 1024
STATUS_TEXT = {200: "OK", 202: "Accepted", 204: "No Content", 400: "Bad Request", 404: "Not Found",
               405: "Method Not Allowed", 413: "Payload Too Large", 500: "Internal Server Error",
               503: "Service Unavailable"}


def _dashboard_html() -> bytes:
    return resources.files("symphony").joinpath("dashboard.html").read_bytes()


class HttpServer:
    def __init__(self, orchestrator, host: str = "127.0.0.1", port: int = 0):
        self.orchestrator = orchestrator
        self.host = host
        self.port = port
        self._server: asyncio.base_events.Server | None = None
        self._html: bytes | None = None

    async def start(self) -> int:
        # `host` may list several addresses, e.g. "0.0.0.0,::" for IPv4 + IPv6.
        hosts = [h.strip() for h in self.host.split(",") if h.strip()] or ["127.0.0.1"]
        self._server = await asyncio.start_server(self._handle, hosts if len(hosts) > 1 else hosts[0], self.port)
        sock = self._server.sockets[0]
        self.port = sock.getsockname()[1]
        log.info(kv(action="http_server", outcome="listening", host=self.host, port=self.port))
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------ protocol

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                request_line = await asyncio.wait_for(reader.readline(), timeout=10)
            except (asyncio.TimeoutError, ConnectionError, ValueError):
                return
            parts = request_line.decode("latin-1").strip().split(" ")
            if len(parts) < 2:
                await self._send_json(writer, 400, _error("bad_request", "malformed request line"))
                return
            method, target = parts[0].upper(), parts[1]
            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10)
                if not line or line in (b"\r\n", b"\n"):
                    break
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            length = int(headers.get("content-length") or 0)
            if length > MAX_BODY_BYTES:
                await self._send_json(writer, 413, _error("payload_too_large", "request body too large"))
                return
            if length:
                await asyncio.wait_for(reader.readexactly(length), timeout=10)
            status, content_type, body, extra = self._route(method, target)
            await self._send(writer, status, content_type, body, extra, head=(method == "HEAD"))
        except Exception:
            log.exception(kv(action="http_request", outcome="failed"))
            try:
                await self._send_json(writer, 500, _error("internal_error", "unexpected server error"))
            except Exception:
                pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    def _route(self, method: str, target: str) -> tuple[int, str, bytes, dict[str, str]]:
        path = urllib.parse.urlsplit(target).path
        if path in ("/", "/index.html"):
            if method not in ("GET", "HEAD"):
                return self._method_not_allowed("GET")
            if self._html is None:
                self._html = _dashboard_html()
            return 200, "text/html; charset=utf-8", self._html, {}
        if path == "/favicon.ico":
            return 204, "text/plain", b"", {}
        if path == "/api/v1/state":
            if method not in ("GET", "HEAD"):
                return self._method_not_allowed("GET")
            try:
                return self._json(200, self.orchestrator.snapshot())
            except Exception as exc:
                log.exception(kv(action="snapshot", outcome="failed"))
                return self._json(503, _error("unavailable", f"snapshot unavailable: {exc}"))
        if path == "/api/v1/refresh":
            if method != "POST":
                return self._method_not_allowed("POST")
            coalesced = self.orchestrator.request_refresh()
            return self._json(202, {
                "queued": True,
                "coalesced": coalesced,
                "requested_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "operations": ["poll", "reconcile"],
            })
        if path.startswith("/api/v1/"):
            identifier = urllib.parse.unquote(path[len("/api/v1/"):])
            if not identifier or "/" in identifier:
                return self._json(404, _error("not_found", "unknown route"))
            if method not in ("GET", "HEAD"):
                return self._method_not_allowed("GET")
            details = self.orchestrator.issue_details(identifier)
            if details is None:
                return self._json(404, _error("issue_not_found", f"issue {identifier} is unknown to the current runtime state"))
            return self._json(200, details)
        return self._json(404, _error("not_found", f"no route for {path}"))

    @staticmethod
    def _json(status: int, payload: Any) -> tuple[int, str, bytes, dict[str, str]]:
        return status, "application/json", json.dumps(payload, default=str).encode("utf-8"), {}

    def _method_not_allowed(self, allowed: str):
        status, ctype, body, _ = self._json(405, _error("method_not_allowed", f"use {allowed}"))
        return status, ctype, body, {"Allow": allowed}

    async def _send_json(self, writer, status: int, payload: Any) -> None:
        _, ctype, body, extra = self._json(status, payload)
        await self._send(writer, status, ctype, body, extra)

    @staticmethod
    async def _send(writer, status: int, content_type: str, body: bytes, extra: dict[str, str], head: bool = False) -> None:
        lines = [
            f"HTTP/1.1 {status} {STATUS_TEXT.get(status, 'OK')}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Cache-Control: no-store",
            "Connection: close",
        ] + [f"{k}: {v}" for k, v in extra.items()]
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + (b"" if head else body))
        await writer.drain()


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}
