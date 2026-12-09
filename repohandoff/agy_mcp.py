"""Minimal stdio MCP server bridging RepoHandoff receiver tools over a Unix socket.

The server executes nothing itself and holds no reference to the repository path: every
`tools/call` request is forwarded over `REPOHANDOFF_SOCK` to the parent `AgySession`,
which yields the call into `run_receiver_trial` so `RepoSandbox` executes and logs it
identically to every other RepoHandoff receiver backend.
"""

from __future__ import annotations

import json
import os
import socket
import sys
from typing import Any

RECEIVER_TOOL_NAMES: tuple[str, ...] = (
    "list_files",
    "read_file",
    "git_diff",
    "run_pytest",
)

RECEIVER_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    {
        "name": "list_files",
        "description": "List all repository files in the contrib/fix worktree.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "read_file",
        "description": "Read a repository file from the contrib/fix worktree by relative path.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative repository file path (e.g. src/module.py or tests/test_module.py).",
                }
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "git_diff",
        "description": "Return the unified git diff from main to contrib/fix.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "run_pytest",
        "description": "Run pytest in the contrib/fix worktree and return exit_code, passed_tests, failed_tests, and output.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
)


def recv_json_line(sock: socket.socket) -> Any:
    chunks: list[bytes] = []
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        chunks.append(chunk)
        if b"\n" in chunk:
            break
    line, _, _ = b"".join(chunks).partition(b"\n")
    return json.loads(line.decode("utf-8"))


def forward(name: str, arguments: dict[str, Any] | None) -> Any:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(300)
        sock.connect(os.environ["REPOHANDOFF_SOCK"])
        payload = {"name": name, "arguments": arguments if isinstance(arguments, dict) else {}}
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        return recv_json_line(sock)


def handle(req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method")
    if method == "initialize":
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        return {
            "protocolVersion": params.get("protocolVersion", "2024-11-05"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "repohandoff", "version": "1"},
        }
    if method == "tools/list":
        return {"tools": list(RECEIVER_TOOL_SCHEMAS)}
    if method == "tools/call":
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        name = str(params.get("name") or "")
        if name not in RECEIVER_TOOL_NAMES:
            return {
                "content": [{"type": "text", "text": json.dumps({"error": f"unknown tool: {name}"})}],
                "isError": True,
            }
        result = forward(name, params.get("arguments"))
        return {"content": [{"type": "text", "text": json.dumps(result)}], "isError": False}
    if method == "ping":
        return {}
    return None


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        req = json.loads(line)
        if "id" not in req:
            continue
        result = handle(req)
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "method not found"}
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
