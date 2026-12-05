#!/usr/bin/env python3
"""Fake Codex app-server for tests: newline-delimited JSON-RPC over stdio.

Usage: fake_codex.py --mode MODE [--capture FILE]
Every message received is appended to the capture file as a JSON line, plus a final
{"_env": {...}} record describing selected environment variables.
"""

import argparse
import json
import os
import sys
import time

parser = argparse.ArgumentParser()
parser.add_argument("--mode", default="ok")
parser.add_argument("--capture", default=None)
parser.add_argument("--state-after", default="Done", help="state used by the tool mode")
args = parser.parse_args()


def capture(record):
    if args.capture:
        with open(args.capture, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")


def send(message):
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


capture({"_env": {"LINEAR_API_KEY": os.environ.get("LINEAR_API_KEY"), "SECRET_TOKEN": os.environ.get("SECRET_TOKEN"),
                  "cwd": os.getcwd()}})
sys.stderr.write("fake codex: diagnostic line that must not be parsed as protocol\n")
sys.stderr.flush()

if args.mode == "silent_startup":
    time.sleep(30)
    sys.exit(0)

turns = 0
tokens = 0
while True:
    msg = read()
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {"userAgent": "fake-codex/0.0"}})
    elif method == "initialized":
        pass
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thr_1"}}})
        send({"method": "thread/started", "params": {"thread": {"id": "thr_1"}}})
    elif method == "turn/start":
        turns += 1
        turn_id = f"turn_{turns}"
        send({"id": msg["id"], "result": {"turn": {"id": turn_id, "status": "inProgress", "items": []}}})
        if args.mode == "exit":
            sys.exit(3)
        send({"method": "turn/started", "params": {"threadId": "thr_1", "turn": {"id": turn_id}}})
        print("this line is not json", flush=True)
        tokens += 100
        send({"method": "thread/tokenUsage/updated", "params": {"threadId": "thr_1", "turnId": turn_id, "tokenUsage": {
            "total": {"inputTokens": tokens, "outputTokens": tokens // 2, "totalTokens": tokens + tokens // 2},
            "last": {"inputTokens": 100, "outputTokens": 50, "totalTokens": 150}}}})
        send({"method": "account/rateLimits/updated", "params": {"rateLimits": {"primary": {"usedPercent": 12.5}}}})
        send({"method": "item/completed", "params": {"item": {"type": "agentMessage", "id": "m1", "text": f"working turn {turns}"}}})
        if args.mode == "tool":
            send({"id": 900, "method": "item/tool/call", "params": {"threadId": "thr_1", "turnId": turn_id, "callId": "c1",
                  "tool": "tracker_update_issue", "arguments": {"state": args.state_after, "comment": "finished by fake codex"}}})
            wait_response(900)
        elif args.mode == "unsupported_tool":
            send({"id": 901, "method": "item/tool/call", "params": {"tool": "does_not_exist", "arguments": {}}})
            wait_response(901)
        elif args.mode == "approval":
            send({"id": 902, "method": "item/commandExecution/requestApproval", "params": {"command": "ls"}})
            wait_response(902)
        elif args.mode == "unknown_request":
            send({"id": 903, "method": "some/unknownRequest", "params": {}})
            wait_response(903)
        elif args.mode == "input":
            send({"id": 904, "method": "item/tool/requestUserInput", "params": {"questions": [{"id": "q1", "question": "Which?", "options": []}]}})
            time.sleep(30)
        elif args.mode == "hang":
            time.sleep(30)
        if args.mode == "fail":
            send({"method": "turn/completed", "params": {"threadId": "thr_1", "turn": {"id": turn_id, "status": "failed",
                  "error": {"message": "model exploded"}}}})
        elif args.mode == "slow":
            time.sleep(0.3)
            send({"method": "turn/completed", "params": {"threadId": "thr_1", "turn": {"id": turn_id, "status": "completed"}}})
        else:
            send({"method": "turn/completed", "params": {"threadId": "thr_1", "turn": {"id": turn_id, "status": "completed"}}})
