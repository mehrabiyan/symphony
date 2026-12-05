"""Command-line entrypoint (SPEC 17.7): `symphony [path-to-WORKFLOW.md] [--port N]`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys

from . import __version__
from .config import ConfigError
from .logutil import configure_logging, kv
from .orchestrator import Orchestrator, StartupError, WorkflowStore
from .workflow import WorkflowError, resolve_workflow_path

log = logging.getLogger("symphony.cli")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="symphony", description="Orchestrate coding agents against tracker issues.")
    parser.add_argument("workflow", nargs="?", help="path to WORKFLOW.md (default: ./WORKFLOW.md)")
    parser.add_argument("--port", type=int, default=None,
                        help="enable the HTTP dashboard/API on this port (0 = ephemeral); overrides server.port")
    parser.add_argument("--host", default=None, help="HTTP bind host(s), comma-separated, e.g. 0.0.0.0,:: (default: server.host or 127.0.0.1)")
    parser.add_argument("--logs-root", default=None, help="directory for symphony.log and per-issue Codex session logs")
    parser.add_argument("--log-level", default=os.environ.get("SYMPHONY_LOG_LEVEL", "info"),
                        choices=["debug", "info", "warning", "error"])
    parser.add_argument("--version", action="version", version=f"symphony {__version__}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    configure_logging(args.log_level, args.logs_root)
    path = resolve_workflow_path(args.workflow)
    if not os.path.isfile(path):
        which = "explicit workflow path" if args.workflow else "default ./WORKFLOW.md"
        log.error(kv(action="startup", outcome="failed", reason=f"{which} not found", path=path))
        print(f"symphony: workflow file not found: {path}", file=sys.stderr)
        return 1
    store = WorkflowStore(path)
    try:
        store.load_initial()
    except (WorkflowError, ConfigError) as exc:
        log.error(kv(action="startup", outcome="failed", reason=f"{exc.code}: {exc.message}", path=path))
        print(f"symphony: startup failed: {exc.code}: {exc.message}", file=sys.stderr)
        return 1
    try:
        return asyncio.run(_run(store, args))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # abnormal host exit
        log.exception(kv(action="host", outcome="crashed", reason=str(exc)))
        return 1


async def _run(store: WorkflowStore, args: argparse.Namespace) -> int:
    orchestrator = Orchestrator(store, logs_root=os.path.abspath(args.logs_root) if args.logs_root else None)
    try:
        await orchestrator.start()
    except StartupError as exc:
        print(f"symphony: startup failed: {exc}", file=sys.stderr)
        return 1

    http = None
    port = args.port if args.port is not None else store.config.server.port
    if port is not None:
        from .http_server import HttpServer

        host = args.host or store.config.server.host
        http = HttpServer(orchestrator, host=host, port=port)
        try:
            bound = await http.start()
            shown = host.split(",")[0].strip()
            shown = f"[{shown}]" if ":" in shown else shown
            print(f"symphony: dashboard at http://{shown}:{bound}/", file=sys.stderr)
        except OSError as exc:
            log.error(kv(action="http_server", outcome="failed", reason=str(exc)))
            print(f"symphony: cannot bind HTTP server: {exc}", file=sys.stderr)
            await orchestrator.stop()
            return 1

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    log.info(kv(action="startup", outcome="running"))
    await stop.wait()
    log.info(kv(action="shutdown", outcome="started"))
    if http:
        await http.stop()
    await orchestrator.stop()
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
