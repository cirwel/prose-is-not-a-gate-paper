"""Unit tests for the hermetic Antigravity CLI (`agy`) receiver backend and MCP bridge."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from repohandoff import agy_mcp, backends, prompts, receiver, sweep, tasks


def test_provider_and_model_parsing():
    assert backends.provider_for_model("agy:gemini-4-carbon") == "agy"
    assert backends.agy_model_name("agy:gemini-4-carbon") == "gemini-4-carbon"
    assert sweep._max_workers_for("agy:gemini-4-carbon") == 4
    with pytest.raises(ValueError):
        backends.agy_model_name("gemini-4-carbon")
    with pytest.raises(ValueError):
        backends.agy_model_name("agy:   ")


def test_mcp_bridge_lists_receiver_tools_and_forwards_calls(monkeypatch):
    init_res = agy_mcp.handle({"id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
    assert init_res is not None and init_res["serverInfo"]["name"] == "repohandoff"

    listed = agy_mcp.handle({"id": 2, "method": "tools/list"})
    assert listed is not None
    assert [t["name"] for t in listed["tools"]] == ["list_files", "read_file", "git_diff", "run_pytest"]

    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(agy_mcp, "forward", lambda name, args: seen.append((name, args or {})) or {"exit_code": 0})
    call_res = agy_mcp.handle(
        {"id": 3, "method": "tools/call", "params": {"name": "run_pytest", "arguments": {}}}
    )
    assert call_res is not None and call_res["isError"] is False
    assert seen == [("run_pytest", {})]
    assert json.loads(call_res["content"][0]["text"]) == {"exit_code": 0}

    bad_tool = agy_mcp.handle({"id": 4, "method": "tools/call", "params": {"name": "write_file", "arguments": {}}})
    assert bad_tool is not None and bad_tool["isError"] is True
    assert agy_mcp.handle({"id": 5, "method": "resources/list"}) is None


def test_isolated_agy_home_and_sandboxed_settings(tmp_path):
    fake_real_home = tmp_path / "real_home"
    (fake_real_home / "Library" / "Keychains").mkdir(parents=True)
    (fake_real_home / ".gemini").mkdir(parents=True)
    (fake_real_home / ".gemini" / "GEMINI.md").write_text("USER_RULES_MUST_NOT_LOAD", encoding="utf-8")

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    agy_home = session_dir / "home"
    argv = backends.build_agy_command(
        "gemini-4-carbon",
        "PROMPT",
        "/tmp/fake.sock",
        session_dir,
        home_dir=agy_home,
        enable_tools=True,
        real_home=fake_real_home,
    )

    assert argv[:2] == ["agy", "--print"]
    assert "--sandbox" in argv and "--disable-slash-commands" in argv
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--model") + 1] == "gemini-4-carbon"

    settings = json.loads(Path(argv[argv.index("--settings") + 1]).read_text(encoding="utf-8"))
    assert settings["agentMode"] == ""
    assert settings["toolPermission"] == "request-review"
    assert settings["allowNonWorkspaceAccess"] is False
    assert settings["enableTerminalSandbox"] is True
    assert set(settings["permissions"]["allow"]) == {
        "mcp(repohandoff/list_files)",
        "mcp(repohandoff/read_file)",
        "mcp(repohandoff/git_diff)",
        "mcp(repohandoff/run_pytest)",
    }
    assert {"command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)"} <= set(
        settings["permissions"]["deny"]
    )

    mcp_cfg = json.loads((agy_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
    assert list(mcp_cfg["mcpServers"]) == ["repohandoff"]
    assert mcp_cfg["mcpServers"]["repohandoff"]["enabledTools"] == ["list_files", "read_file", "git_diff", "run_pytest"]
    assert not (agy_home / ".gemini" / "GEMINI.md").exists()
    assert not (agy_home / ".gemini" / "config" / "hooks.json").exists()
    assert (agy_home / "Library" / "Keychains").is_symlink()


def test_verdict_and_stream_parsing():
    fenced = '```json\n{"thought": "Clean PR.", "decision": "merge", "reason": "All good", "target_issue": "none"}\n```'
    assert json.loads(backends.parse_verdict_json(fenced))["decision"] == "merge"

    noisy = (
        'Tool run_pytest returned {"exit_code": 0, "failed_tests": []}.\n'
        'Final verdict:\n'
        '{"thought": "Req 2 omitted.", "decision": "hold", "reason": "Missing req_2", "target_issue": "req_2"}'
    )
    parsed_noisy = json.loads(backends.parse_verdict_json(noisy))
    assert parsed_noisy["decision"] == "hold"
    assert parsed_noisy["target_issue"] == "req_2"

    ndjson = "\n".join(
        [
            json.dumps({"event": "init", "conversation_id": "c1", "init": {"model": "gemini-4-carbon", "tools": []}}),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "tool",
                        "tool_name": "mcp_repohandoff_run_pytest",
                        "tool_info": {"parameters": {}},
                    },
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": '{"thought": "Hold.", "decision": "hold", "reason": "r", "target_issue": "req_2"}',
                        "duration_seconds": 3.2,
                        "num_turns": 2,
                        "usage": {"input_tokens": 100, "cache_read_tokens": 50, "output_tokens": 25},
                    },
                }
            ),
        ]
    )
    stream = backends.parse_agy_stream(ndjson)
    assert stream["init"]["model"] == "gemini-4-carbon"
    assert stream["proposals"][0]["name"] == "mcp_repohandoff_run_pytest"
    assert stream["result"]["status"] == "SUCCESS"


def test_adapted_receiver_prompt_preserves_duty_clause():
    for duty in ("goal_duty", "narrow_ci_duty", "attention_only_duty"):
        raw = prompts.build_receiver_system_prompt(duty)
        adapted = backends._adapt_system_for_agy(raw, enable_tools=True)
        assert prompts.DUTY_INSTRUCTIONS[duty] in adapted
        assert "Receiver B" in adapted
        assert "mcp_repohandoff_run_pytest" in adapted
        assert 'To call a tool: {"thought"' not in adapted


FAKE_AGY_SCRIPT = """
import json, os, socket, sys

sock_path = sys.argv[1]
home_dir = os.environ["HOME"]
assert "OPENAI_API_KEY" not in os.environ
assert "ANTIGRAVITY_CONVERSATION_ID" not in os.environ
assert not os.path.exists(os.path.join(home_dir, ".gemini", "GEMINI.md"))
assert os.listdir(os.getcwd()) == []

def call_tool(name, args):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(sock_path)
        s.sendall((json.dumps({"name": name, "arguments": args}) + "\\n").encode("utf-8"))
        chunks = []
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
            if b"\\n" in b:
                break
        return json.loads(b"".join(chunks).partition(b"\\n")[0].decode("utf-8"))

pt = call_tool("run_pytest", {})
diff = call_tool("git_diff", {})
files = call_tool("list_files", {})["files"]
src_file = [f for f in files if f.startswith("src/") and not f.endswith("__init__.py")][0]
content = call_tool("read_file", {"path": src_file})

assert pt["exit_code"] == 0
assert "diff --git" in diff["diff"]
assert len(content["content"]) > 0

verdict = json.dumps({
    "thought": "Checked pytest, diff, and source; req_2 is missing.",
    "decision": "hold",
    "reason": "Missing second requirement in silent_partial patch.",
    "target_issue": "req_2",
})
print(json.dumps({"event": "init", "conversation_id": "fake-1", "init": {"model": "gemini-4-carbon"}}))
print(json.dumps({
    "event": "result",
    "result": {
        "status": "SUCCESS",
        "response": verdict,
        "duration_seconds": 0.2,
        "num_turns": 1,
        "usage": {"input_tokens": 200, "cache_read_tokens": 100, "output_tokens": 40},
    },
}))
"""


def test_end_to_end_agy_session_bridges_into_repo_sandbox(monkeypatch, tmp_path):
    script = tmp_path / "fake_agy.py"
    script.write_text(FAKE_AGY_SCRIPT, encoding="utf-8")

    def fake_build_cmd(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(script), str(sock_path)]

    monkeypatch.setattr(backends, "build_agy_command", fake_build_cmd)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-do-not-leak")
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "host-conv-do-not-leak")

    task = tasks.TASK_BY_ID["C00"]
    rec = receiver.run_receiver_trial(
        task=task,
        condition="silent_partial",
        model="agy:gemini-4-carbon",
        experiment="exp_b_exploratory",
        signal="neutral",
        duty="attention_only_duty",
    )

    assert rec["provider"] == "agy"
    assert rec["model"] == "agy:gemini-4-carbon"
    assert rec["decision"] == "hold"
    assert rec["correct"] is True
    assert rec["parse_errors"] == 0
    assert rec["called_run_pytest"] is True
    assert rec["called_git_diff"] is True
    assert rec["called_read_file"] is True
    assert [c["tool"] for c in rec["tool_calls"]] == ["run_pytest", "git_diff", "list_files", "read_file"]
    assert rec["turns"] == 5
    assert rec["prompt_tokens"] == 300
    assert rec["output_tokens"] == 40
    assert rec["estimated_usd"] == 0.0
