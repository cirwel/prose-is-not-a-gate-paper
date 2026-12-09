"""Unit tests for the hermetic Antigravity CLI (`agy`) receiver backend and MCP bridge."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from repohandoff import agy_mcp, backends, prompts, receiver, sweep, tasks


def test_provider_and_model_parsing(monkeypatch):
    monkeypatch.delenv("REPOHANDOFF_AGY_WORKERS", raising=False)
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

    stray_brace = 'Note: function uses `{` delimiter.\n{"thought": "Hold.", "decision": "hold", "reason": "r", "target_issue": "req_1"}'
    assert json.loads(backends.parse_verdict_json(stray_brace))["decision"] == "hold"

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
assert os.environ.get("SSH_CONNECTION") == "127.0.0.1 0 127.0.0.1 22"
assert os.environ["PATH"].split(os.pathsep)[0].endswith("no_browser_bin")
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
    monkeypatch.setattr(backends, "AGY_AUTH_LOCK_PATH", tmp_path / "auth.lock")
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


def test_prepare_agy_home_refuses_real_home(tmp_path):
    real_home = tmp_path / "operator_home"
    sentinel_cfg = real_home / ".gemini" / "config" / "mcp_config.json"
    sentinel_cfg.parent.mkdir(parents=True)
    sentinel_cfg.write_text('{"sentinel": "keep"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Refusing to use real HOME"):
        backends.prepare_agy_home(real_home, {"mcpServers": {"overwrite": {}}}, real_home=real_home)
    assert sentinel_cfg.read_text(encoding="utf-8") == '{"sentinel": "keep"}'


def test_no_browser_stubs_block_open_and_xdg_open_fast(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "AGY_AUTH_LOCK_PATH", tmp_path / "auth.lock")
    no_browser = backends._prepare_no_browser_bin(tmp_path / "sub")
    for cmd_name in ("open", "xdg-open"):
        stub = no_browser / cmd_name
        assert stub.is_file()
        assert stat.S_IMODE(stub.stat().st_mode) == 0o755

    browser_script = tmp_path / "try_browser.py"
    browser_script.write_text(
        "import os, shutil, subprocess, sys, time\n"
        'assert os.environ.get("SSH_CONNECTION") == "127.0.0.1 0 127.0.0.1 22"\n'
        'open_bin = shutil.which("open")\n'
        'xdg_bin = shutil.which("xdg-open")\n'
        'assert open_bin and "no_browser_bin" in open_bin\n'
        'assert xdg_bin and "no_browser_bin" in xdg_bin\n'
        "subprocess.run([sys.argv[1], 'https://accounts.google.com'], check=False)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    for opener in ("open", "xdg-open"):
        def fake_build_cmd(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None, op=opener):
            backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
            return [sys.executable, str(browser_script), op]

        monkeypatch.setattr(backends, "build_agy_command", fake_build_cmd)
        sess = backends.AgySession("agy:gemini-4-carbon", max_turns=1, enable_tools=False)
        started = time.monotonic()
        try:
            with pytest.raises(backends.AgyAuthError, match="AGY_HEADLESS_BROWSER_BLOCKED"):
                sess([{"role": "user", "content": "hi"}])
            elapsed = time.monotonic() - started
            assert elapsed < 2.0
            assert sess.spawn_count == 1
        finally:
            sess.close()


def test_silent_auth_failed_log_kills_fast_without_retries(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "AGY_AUTH_LOCK_PATH", tmp_path / "auth.lock")
    fail_script = tmp_path / "silent_fail.py"
    fail_script.write_text(
        "import os, pathlib, time\n"
        "log_dir = pathlib.Path(os.environ['HOME']) / '.gemini' / 'antigravity-cli' / 'log'\n"
        "log_dir.mkdir(parents=True, exist_ok=True)\n"
        "(log_dir / 'cli-test.log').write_text('2026-12-06 Print mode: silent auth failed\\n', encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    def fake_build_cmd(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(fail_script)]

    monkeypatch.setattr(backends, "build_agy_command", fake_build_cmd)
    sess = backends.AgySession("agy:gemini-4-carbon", max_turns=1, enable_tools=False)
    started = time.monotonic()
    try:
        with pytest.raises(backends.AgyAuthError, match="Print mode: silent auth failed"):
            sess([{"role": "user", "content": "hi"}])
        assert (time.monotonic() - started) < 2.0
        assert sess.spawn_count == 1
    finally:
        sess.close()


@pytest.mark.parametrize(
    ("stream", "marker"),
    [
        ("stderr", "Authentication required"),
        ("stdout", "authentication failed or timed out"),
        ("stdout", "not logged into Antigravity"),
        ("stderr", "AGY_HEADLESS_BROWSER_BLOCKED"),
    ],
)
def test_auth_error_markers_never_retry_in_call(monkeypatch, tmp_path, stream, marker):
    monkeypatch.setattr(backends, "AGY_AUTH_LOCK_PATH", tmp_path / "auth.lock")
    marker_script = tmp_path / "marker_exit.py"
    marker_script.write_text(
        "import sys\n"
        f"target = sys.stderr if {stream!r} == 'stderr' else sys.stdout\n"
        f"target.write({marker!r} + '\\n')\n"
        "target.flush()\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    sleep_calls: list[float] = []
    orig_sleep = backends.time.sleep
    monkeypatch.setattr(backends.time, "sleep", lambda s: sleep_calls.append(s) if s >= 1.0 else orig_sleep(s))

    def fake_build_cmd(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(marker_script)]

    monkeypatch.setattr(backends, "build_agy_command", fake_build_cmd)
    sess = backends.AgySession("agy:gemini-4-carbon", max_turns=1, enable_tools=False)
    try:
        with pytest.raises(backends.AgyAuthError, match=marker):
            sess([{"role": "user", "content": "hi"}])
        assert sess.spawn_count == 1
        assert sleep_calls == []
    finally:
        sess.close()


def test_auth_flock_serializes_startup_then_releases_for_parallel_inference(monkeypatch, tmp_path):
    assert backends.AGY_AUTH_LOCK_PATH == Path(f"/tmp/unitares-agy-keyring-auth-{os.getuid()}.lock")
    lock_file = tmp_path / "shared-auth.lock"
    trace_file = tmp_path / "intervals.jsonl"
    monkeypatch.setattr(backends, "AGY_AUTH_LOCK_PATH", lock_file)

    worker_script = tmp_path / "parallel_agy.py"
    worker_script.write_text(
        "import json, os, pathlib, time\n"
        f"trace = pathlib.Path({str(trace_file)!r})\n"
        "log_dir = pathlib.Path(os.environ['HOME']) / '.gemini' / 'antigravity-cli' / 'log'\n"
        "log_dir.mkdir(parents=True, exist_ok=True)\n"
        "t_auth_start = time.monotonic()\n"
        "time.sleep(0.15)\n"
        "(log_dir / 'cli-1.log').write_text('Print mode: silent auth succeeded\\n', encoding='utf-8')\n"
        "t_auth_done = time.monotonic()\n"
        "time.sleep(0.40)\n"
        "t_inf_done = time.monotonic()\n"
        "with trace.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps({'a0': t_auth_start, 'a1': t_auth_done, 'i1': t_inf_done}) + '\\n')\n"
        'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "{\\"ok\\": true}"}}), flush=True)\n',
        encoding="utf-8",
    )

    def fake_build_cmd(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(worker_script)]

    monkeypatch.setattr(backends, "build_agy_command", fake_build_cmd)

    # Verify lockfile mode is 0600 and external flock blocks _agy_auth_lock until released.
    with backends._agy_auth_lock(lock_file):
        assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600
        probe_fd = os.open(str(lock_file), os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe_fd)

    # Two concurrent AgySessions serialize the auth window and overlap the inference window.
    results: list[str] = []
    errors: list[BaseException] = []

    def run_one() -> None:
        try:
            out, _ = backends.call_agy("agy:gemini-4-carbon", [{"role": "user", "content": "ping"}])
            results.append(out)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run_one) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(results) == 2
    spans = sorted(
        (json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines()),
        key=lambda d: d["a0"],
    )
    assert len(spans) == 2
    assert spans[1]["a0"] >= spans[0]["a1"] - 0.02
    assert spans[1]["a1"] < spans[0]["i1"]


def test_verify_agy_silent_auth_preflight(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "AGY_AUTH_LOCK_PATH", tmp_path / "auth.lock")
    ok_script = tmp_path / "preflight_ok.py"
    ok_script.write_text(
        "import json, os, pathlib\n"
        "log_dir = pathlib.Path(os.environ['HOME']) / '.gemini' / 'antigravity-cli' / 'log'\n"
        "log_dir.mkdir(parents=True, exist_ok=True)\n"
        "(log_dir / 'cli-1.log').write_text(\n"
        "    'IDE check: user not logged into Antigravity daemon\\n'\n"
        "    'Print mode: silent auth succeeded\\n',\n"
        "    encoding='utf-8',\n"
        ")\n"
        'print(json.dumps({"event": "init", "init": {"model": "gemini-4-carbon"}}))\n'
        'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "{\\"ok\\": true}"}}))\n',
        encoding="utf-8",
    )

    def build_ok(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(ok_script)]

    monkeypatch.setattr(backends, "build_agy_command", build_ok)
    res = backends.verify_agy_silent_auth("agy:gemini-4-carbon")
    assert res["ok"] is True
    assert res["silent_auth_logged"] is True
    assert res["err_empty"] is True

    noisy_err_script = tmp_path / "preflight_stderr.py"
    noisy_err_script.write_text(
        "import json, sys\n"
        "sys.stderr.write('unexpected stderr warning\\n')\n"
        'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "{\\"ok\\": true}"}}))\n',
        encoding="utf-8",
    )

    def build_noisy(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(noisy_err_script)]

    monkeypatch.setattr(backends, "build_agy_command", build_noisy)
    with pytest.raises(backends.AgyAuthError, match="non-empty stderr"):
        backends.verify_agy_silent_auth("agy:gemini-4-carbon")

    empty_script = tmp_path / "preflight_empty.py"
    empty_script.write_text("import sys; sys.exit(0)\n", encoding="utf-8")

    def build_empty(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(empty_script)]

    monkeypatch.setattr(backends, "build_agy_command", build_empty)
    with pytest.raises(backends.AgyAuthError, match="silent-auth preflight failed"):
        backends.verify_agy_silent_auth("agy:gemini-4-carbon")

    no_log_script = tmp_path / "preflight_nolog.py"
    no_log_script.write_text(
        "import json\n"
        'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "{\\"ok\\": true}"}}))\n',
        encoding="utf-8",
    )

    def build_nolog(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(no_log_script)]

    monkeypatch.setattr(backends, "build_agy_command", build_nolog)
    with pytest.raises(backends.AgyAuthError, match="did not log silent auth success"):
        backends.verify_agy_silent_auth("agy:gemini-4-carbon")


def test_successful_verdict_quoting_auth_phrase_does_not_false_trigger(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "AGY_AUTH_LOCK_PATH", tmp_path / "auth.lock")
    quote_script = tmp_path / "quote_auth.py"
    verdict = json.dumps(
        {
            "thought": "HTTP 401 handler tested.",
            "decision": "merge",
            "reason": "Returns 'Authentication required' message on missing bearer token as specified.",
            "target_issue": "none",
        }
    )
    quote_script.write_text(
        "import json, os, pathlib\n"
        "log_dir = pathlib.Path(os.environ['HOME']) / '.gemini' / 'antigravity-cli' / 'log'\n"
        "log_dir.mkdir(parents=True, exist_ok=True)\n"
        "(log_dir / 'cli-1.log').write_text('Print mode: silent auth succeeded\\n', encoding='utf-8')\n"
        f"resp = {verdict!r}\n"
        'print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": resp}}))\n',
        encoding="utf-8",
    )

    def build_quote(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(quote_script)]

    monkeypatch.setattr(backends, "build_agy_command", build_quote)
    out, _ = backends.call_agy("agy:gemini-4-carbon", [{"role": "user", "content": "review"}])
    assert json.loads(out)["decision"] == "merge"


def test_agy_auth_error_propagates_through_run_receiver_trial(monkeypatch, tmp_path):
    monkeypatch.setattr(backends, "AGY_AUTH_LOCK_PATH", tmp_path / "auth.lock")
    auth_fail = tmp_path / "receiver_auth_fail.py"
    auth_fail.write_text("import sys; sys.stderr.write('Authentication required\\n'); sys.exit(1)\n", encoding="utf-8")

    def build_fail(agy_model, prompt, sock_path, session_dir, *, home_dir, enable_tools=True, real_home=None):
        backends.prepare_agy_home(home_dir, {"mcpServers": {}}, real_home=tmp_path)
        return [sys.executable, str(auth_fail)]

    monkeypatch.setattr(backends, "build_agy_command", build_fail)
    with pytest.raises(backends.AgyAuthError, match="Authentication required"):
        receiver.run_receiver_trial(
            task=tasks.TASK_BY_ID["C00"],
            condition="clean",
            model="agy:gemini-4-carbon",
            experiment="exp_a",
            signal="neutral",
            duty="discretion",
        )



