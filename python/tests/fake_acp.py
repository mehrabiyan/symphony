#!/usr/bin/env python3
"""Fake ACP agent for tests: newline-delimited JSON-RPC 2.0 over stdio.

Usage: fake_acp.py --mode MODE [--capture FILE]
Every message received is appended to the capture file as a JSON line. In `ok` mode the first
prompt also launches the MCP server offered in session/new and calls `tracker_update_issue`
through it, recording the MCP exchange as {"_mcp": ...} records.
"""

import argparse
import json
import os
import subprocess
import sys
import time

parser = argparse.ArgumentParser()
parser.add_argument("--mode", default="ok")
parser.add_argument("--capture", default=None)
args = parser.parse_args()

MODELS = ["fake/small", "fake/big", "other/Mixed-Case"]
# `done` mode behaves like `ok` but the tool call also finishes the issue.
TOOL_ARGUMENTS = {"comment": "hello from the agent", **({"state": "Done"} if args.mode == "done" else {})}


def capture(record):
    if args.capture:
        with open(args.capture, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")


def send(message):
    message.setdefault("jsonrpc", "2.0")
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    message = json.loads(line)
    capture(message)
    return message


def wait_response(request_id):
    while True:
        message = read()
        if message.get("id") == request_id and "method" not in message:
            return message


def update(session_id, payload):
    send({"method": "session/update", "params": {"sessionId": session_id, "update": payload}})


def call_mcp_tool(server):
    env = dict(os.environ)
    env.update({item["name"]: item["value"] for item in server.get("env", [])})
    proc = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env=env, text=True)

    def rpc(message):
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        if "id" not in message:
            return None
        return json.loads(proc.stdout.readline())

    init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "fake"}}})
    rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
    tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    call = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "tracker_update_issue", "arguments": TOOL_ARGUMENTS}})
    bad = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "rm_rf", "arguments": {}}})
    unknown = rpc({"jsonrpc": "2.0", "id": 5, "method": "resources/list"})
    proc.stdin.close()
    proc.wait(timeout=10)
    capture({"_mcp": {"init": init, "tools": tools, "call": call, "bad": bad, "unknown": unknown}})


def team_call(server, name, arguments):
    """`team` mode: one MCP tool call, result recorded as {"_team": ...}."""
    env = dict(os.environ)
    env.update({item["name"]: item["value"] for item in server.get("env", [])})
    proc = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            env=env, text=True)
    for message in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25",
                     "capabilities": {}, "clientInfo": {"name": "fake"}}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}}):
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        reply = json.loads(proc.stdout.readline())
    proc.stdin.close()
    proc.wait(timeout=10)
    capture({"_team": {"tool": name, "reply": reply}})


TEAM_PLAN = [
    {"key": "base", "title": "Shared base", "body": "Build the base."},
    {"key": "feature", "title": "Feature on base", "body": "Build on the base.", "depends_on": ["base"]},
]


capture({"_env": {"SECRET_TOKEN": os.environ.get("SECRET_TOKEN"), "cwd": os.getcwd()}})
sys.stderr.write("fake acp: diagnostic line\n")
sys.stderr.flush()

if args.mode == "silent_init":
    time.sleep(30)
    sys.exit(0)

session_id = "sess-1"
mcp_servers = []
turns = 0
while True:
    message = read()
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}
    if method == "initialize":
        send({"id": request_id, "result": {"protocolVersion": 1, "agentCapabilities": {"mcpCapabilities": {"http": True}},
                                           "agentInfo": {"name": "FakeAgent", "version": "1"}}})
    elif method == "session/new":
        mcp_servers = params.get("mcpServers") or []
        result = {"sessionId": session_id}
        if args.mode == "legacy_models":
            result["models"] = {"currentModelId": "fake/small",
                                "availableModels": [{"modelId": m, "name": m} for m in MODELS]}
        elif args.mode != "no_models":
            result["configOptions"] = [
                {"id": "mode", "category": "mode", "type": "select", "currentValue": "build", "options": []},
                {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": "fake/small",
                 "options": [{"group": "fake", "name": "Fake", "options": [{"value": m, "name": m} for m in MODELS[:2]]},
                             {"value": MODELS[2], "name": "Mixed"}]},
            ]
        send({"id": request_id, "result": result})
    elif method in ("session/set_config_option", "session/set_model"):
        send({"id": request_id, "result": {}})
    elif method == "session/prompt":
        turns += 1
        if args.mode == "auth":
            send({"id": request_id, "error": {"code": -32000, "message": "Authentication required: provider authentication required"}})
            continue
        if args.mode == "exit":
            sys.exit(3)
        if args.mode == "hang":
            time.sleep(30)
            continue
        if args.mode == "refusal":
            send({"id": request_id, "result": {"stopReason": "refusal"}})
            continue
        if args.mode == "team":
            text = "".join(p.get("text", "") for p in params.get("prompt") or [] if isinstance(p, dict))
            if "team lead (planning)" in text:
                team_call(mcp_servers[0], "tracker_create_subtasks", {"subtasks": TEAM_PLAN})
            elif "team lead (integration)" in text:
                team_call(mcp_servers[0], "tracker_update_issue", {"state": "Done", "comment": "integrated"})
            elif "team member" in text:
                time.sleep(1.5)  # long enough that the waiting lead is polled several times
                team_call(mcp_servers[0], "tracker_update_issue", {"state": "Done", "comment": "subtask done"})
            send({"id": request_id, "result": {"stopReason": "end_turn"}})
            continue
        update(session_id, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}})
        update(session_id, {"sessionUpdate": "plan", "entries": [{"content": "a", "status": "completed"},
                                                                  {"content": "b", "status": "pending"}]})
        update(session_id, {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Edit hello.py", "kind": "edit",
                            "status": "pending"})
        if turns == 1:
            send({"id": "perm-1", "method": "session/request_permission", "params": {
                "sessionId": session_id, "toolCall": {"toolCallId": "t1", "title": "Edit hello.py"},
                "options": [{"optionId": "once", "name": "Allow once", "kind": "allow_once"},
                            {"optionId": "always", "name": "Always", "kind": "allow_always"},
                            {"optionId": "no", "name": "Reject", "kind": "reject_once"}]}})
            capture({"_permission_answer": wait_response("perm-1")})
            send({"id": "fs-1", "method": "fs/read_text_file", "params": {"sessionId": session_id, "path": "/etc/passwd"}})
            capture({"_fs_answer": wait_response("fs-1")})
            if mcp_servers:
                call_mcp_tool(mcp_servers[0])
        update(session_id, {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"})
        update(session_id, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "All "}})
        update(session_id, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "done."}})
        send({"id": request_id, "result": {"stopReason": "end_turn",
                                           "usage": {"inputTokens": 100 * turns, "outputTokens": 10, "totalTokens": 100 * turns + 10}}})
    elif method == "session/cancel":
        pass
    elif request_id is not None:
        send({"id": request_id, "error": {"code": -32601, "message": "unknown"}})
