"""Stdio <-> Unix-socket relay that exposes Symphony's tracker tools to an agent as an MCP server.

The agent launches `python -m symphony.mcp_bridge <socket>` as a stdio MCP server. This process only
copies newline-delimited JSON-RPC lines both ways; the MCP logic and the tracker credentials stay in
the Symphony process that listens on the socket. Keep this module dependency-free.
"""

from __future__ import annotations

import os
import socket
import sys
import threading


def _pump_stdin(sock: socket.socket) -> None:
    try:
        for line in sys.stdin.buffer:
            sock.sendall(line if line.endswith(b"\n") else line + b"\n")
    except OSError:
        pass
    finally:
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: python -m symphony.mcp_bridge <socket-path>\n")
        return 2
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(argv[1])
    except OSError as exc:
        sys.stderr.write(f"symphony mcp bridge: cannot connect to {argv[1]}: {exc}\n")
        return 1
    threading.Thread(target=_pump_stdin, args=(sock,), daemon=True).start()
    out = sys.stdout.buffer
    with sock.makefile("rb") as stream:
        for line in stream:
            out.write(line)
            out.flush()
    return 0


if __name__ == "__main__":
    code = main(sys.argv)
    sys.stdout.flush()
    os._exit(code)  # do not wait for the stdin pump thread
