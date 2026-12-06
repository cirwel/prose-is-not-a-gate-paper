"""Unified model adapters for Ollama, OpenAI API, Claude CLI, and Antigravity CLI with hard USD circuit breaker."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import select
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterator

from .agy_mcp import RECEIVER_TOOL_NAMES, recv_json_line

OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
MAX_OPENAI_USD = 20.00
DEFAULT_USAGE_LOG = Path("runs/api_usage.jsonl")

# Conservative upper-bound USD per 1M tokens for spend tracking / hard stop.
OPENAI_RATES_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-6.1-sol": (3.00, 12.00),
    "gpt-6-luna": (0.80, 3.20),
    "gpt-5.4-nano": (0.25, 1.00),
}

_NO_TEMPERATURE: set[str] = set()
_SSL_CTX: ssl.SSLContext | None = None
_LOCK = threading.Lock()
_EMPTY_DIR = Path(tempfile.mkdtemp(prefix="rh_cli_"))


class BudgetExceededError(RuntimeError):
    """Raised when cumulative OpenAI spend reaches MAX_OPENAI_USD."""


class AgyAuthError(RuntimeError):
    """Raised when headless Antigravity CLI silent OAuth fails or attempts browser launch."""


def _ssl_context() -> ssl.SSLContext:
    global _SSL_CTX
    if _SSL_CTX is None:
        _SSL_CTX = ssl.create_default_context()
        try:
            import certifi

            _SSL_CTX.load_verify_locations(certifi.where())
        except ImportError:
            pass
    return _SSL_CTX


def load_openai_api_key() -> str:
    env_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if env_key:
        return env_key
    secrets_path = Path.home() / ".config/cirwel/secrets.env"
    if secrets_path.is_file():
        for line in secrets_path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^\s*(?:export\s+)?OPENAI_API_KEY\s*=\s*(.*?)\s*$", line)
            if m:
                val = m.group(1).strip().strip('"').strip("'")
                if val:
                    return val
    raise RuntimeError("OPENAI_API_KEY not set in env or ~/.config/cirwel/secrets.env")


def estimate_usd(model: str, prompt_tokens: int, output_tokens: int) -> float:
    for prefix, (in_rate, out_rate) in OPENAI_RATES_PER_1M.items():
        if model.startswith(prefix):
            return (prompt_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0
    return (prompt_tokens * 5.0 + output_tokens * 15.0) / 1_000_000.0


def current_openai_spend_usd(usage_log: Path = DEFAULT_USAGE_LOG) -> float:
    if not usage_log.is_file():
        return 0.0
    total = 0.0
    for line in usage_log.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        total += float(d.get("estimated_usd", 0.0))
    return total


def iter_json_objects(text: str) -> list[str]:
    """Return every top-level balanced `{...}` substring in `text`."""
    objs: list[str] = []
    idx = 0
    n = len(text)
    while idx < n:
        start = text.find("{", idx)
        if start < 0:
            break
        depth, in_string, escaped = 0, False, False
        end = -1
        for i in range(start, n):
            ch = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            elif ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end < 0:
            idx = start + 1
            continue
        objs.append(text[start:end])
        idx = end
    return objs


def first_json_object(text: str) -> str:
    objs = iter_json_objects(text)
    if objs:
        return objs[0]
    start = text.find("{")
    return text[start:] if start >= 0 else text


def parse_verdict_json(text: str) -> str:
    """Extract the terminal receiver decision JSON object from model output."""
    verdict_objs: list[str] = []
    dict_objs: list[str] = []
    for cand in iter_json_objects(text):
        try:
            parsed = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        dict_objs.append(cand)
        dec = parsed.get("decision")
        if isinstance(dec, str) and dec.lower() in ("merge", "hold") and "tool" not in parsed:
            verdict_objs.append(cand)
    if verdict_objs:
        return verdict_objs[-1]
    if dict_objs:
        return dict_objs[-1]
    return first_json_object(text)


def _render_cli_prompt(messages: list[dict[str, str]]) -> tuple[str, str]:
    system = messages[0]["content"]
    parts = [messages[1]["content"]]
    turn = 0
    for m in messages[2:]:
        if m["role"] == "assistant":
            turn += 1
            parts.append(f"--- Your reply {turn} ---\n{m['content']}")
        else:
            parts.append(f"--- Tool output after reply {turn} ---\n{m['content']}")
    if turn:
        parts.append("Reply with your next single JSON object only.")
    return system, "\n\n".join(parts)


def provider_for_model(model: str) -> str:
    if model.startswith("agy:"):
        return "agy"
    if model.startswith("gpt-"):
        return "openai"
    if model.startswith("claude-"):
        return "claude-cli"
    return "ollama"


def agy_model_name(model: str) -> str:
    if not model.startswith("agy:"):
        raise ValueError(f"Expected agy:<model>, got {model!r}")
    name = model.split(":", 1)[1].strip()
    if not name:
        raise ValueError(f"Empty agy model name in {model!r}")
    return name


def unload_ollama_model(model: str) -> None:
    if provider_for_model(model) != "ollama":
        return
    body = json.dumps({"model": model, "keep_alive": 0}).encode("utf-8")
    req = urllib.request.Request(OLLAMA_CHAT_URL, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15):
            pass
    except Exception:
        pass


def call_ollama(model: str, messages: list[dict[str, str]], seed: int = 0, temperature: float = 0.2) -> tuple[str, dict[str, Any]]:
    last_error: str = "no attempt"
    for attempt in range(6):
        opts: dict[str, Any] = {
            "temperature": temperature if attempt == 0 else min(0.7, round(temperature + 0.12 * attempt, 2)),
            "seed": seed if attempt == 0 else seed + 101 * attempt,
            "num_ctx": 8192,
            "num_predict": 2048 if attempt < 2 else 1024,
        }
        if attempt > 0:
            opts["repeat_penalty"] = round(1.15 + 0.08 * attempt, 2)
            opts["repeat_last_n"] = 256
        req_messages = messages
        if attempt == 5 and messages:
            req_messages = list(messages[:-1]) + [
                {
                    "role": messages[-1]["role"],
                    "content": messages[-1]["content"] + "\n\nReply with ONE valid JSON object only.",
                }
            ]
        body: dict[str, Any] = {
            "model": model,
            "messages": req_messages,
            "stream": False,
            "think": False,
            "options": opts,
        }
        if attempt < 5:
            body["format"] = "json"
        req = urllib.request.Request(
            OLLAMA_CHAT_URL,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        started = time.time()
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.load(resp)
            elapsed = round(time.time() - started, 3)
            msg = data.get("message") or {}
            content = first_json_object(msg.get("content") or "")
            meta = {
                "provider": "ollama",
                "model": model,
                "prompt_tokens": int(data.get("prompt_eval_count") or 0),
                "output_tokens": int(data.get("eval_count") or 0),
                "seconds": elapsed,
                "retry_attempt": attempt,
                "estimated_usd": 0.0,
            }
            return content, meta
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            last_error = f"HTTP {exc.code}: {detail}"
            if exc.code >= 500:
                if "repeat" in detail.lower():
                    if attempt == 5:
                        return '{"error": "ollama_repeat_abort"}', {
                            "provider": "ollama",
                            "model": model,
                            "prompt_tokens": 0,
                            "output_tokens": 0,
                            "seconds": round(time.time() - started, 3),
                            "retry_attempt": attempt,
                            "aborted_repeat": True,
                            "estimated_usd": 0.0,
                        }
                    time.sleep(0.5)
                    continue
                unload_ollama_model(model)
            else:
                raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = repr(exc)[:300]
        time.sleep(min(30, 2 * (2**attempt)))
    raise RuntimeError(f"Ollama failed after retries for {model}: {last_error}")


def call_openai(
    model: str,
    messages: list[dict[str, str]],
    seed: int = 0,
    temperature: float = 0.2,
    usage_log: Path | None = None,
    max_usd: float = MAX_OPENAI_USD,
) -> tuple[str, dict[str, Any]]:
    log_path = usage_log or Path(os.environ.get("REPOHANDOFF_USAGE_LOG", str(DEFAULT_USAGE_LOG)))
    with _LOCK:
        spent = current_openai_spend_usd(log_path)
        if spent >= max_usd:
            raise BudgetExceededError(f"OpenAI spend {spent:.4f} >= cap {max_usd:.2f}")
    key = load_openai_api_key()
    last_error = "no attempt"
    for attempt in range(6):
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "seed": seed,
        }
        if model not in _NO_TEMPERATURE:
            body["temperature"] = temperature
        req = urllib.request.Request(
            OPENAI_CHAT_URL,
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        started = time.time()
        try:
            with urllib.request.urlopen(req, timeout=180, context=_ssl_context()) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            last_error = f"HTTP {exc.code}: {detail}"
            if exc.code == 400 and "temperature" in detail and "temperature" in body:
                _NO_TEMPERATURE.add(model)
                continue
            if exc.code in (408, 409, 429, 500, 502, 503, 504):
                time.sleep(min(45, 3 * (2**attempt)))
                continue
            raise RuntimeError(f"OpenAI HTTP error for {model}: {last_error}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = repr(exc)[:300]
            time.sleep(min(45, 3 * (2**attempt)))
            continue
        usage = data.get("usage") or {}
        ptok = int(usage.get("prompt_tokens") or 0)
        otok = int(usage.get("completion_tokens") or 0)
        resolved = str(data.get("model") or model)
        cost = round(estimate_usd(resolved, ptok, otok), 6)
        meta = {
            "provider": "openai",
            "model": resolved,
            "requested_model": model,
            "prompt_tokens": ptok,
            "output_tokens": otok,
            "seconds": round(time.time() - started, 3),
            "estimated_usd": cost,
        }
        with _LOCK:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(meta) + "\n")
        raw_content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        return first_json_object(raw_content), meta
    raise RuntimeError(f"OpenAI retries exhausted for {model}: {last_error}")


def call_claude_cli(model: str, messages: list[dict[str, str]], seed: int = 0, temperature: float = 0.2) -> tuple[str, dict[str, Any]]:
    del seed, temperature
    system, prompt = _render_cli_prompt(messages)
    last_error = "no attempt"
    for attempt in range(4):
        started = time.time()
        proc = subprocess.run(
            [
                "claude",
                "-p",
                "--model",
                model,
                "--setting-sources",
                "local",
                "--system-prompt",
                system,
                "--tools",
                "",
                "--no-session-persistence",
                "--output-format",
                "json",
                prompt,
            ],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            cwd=str(_EMPTY_DIR),
            timeout=180,
        )
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            last_error = f"exit {proc.returncode}: {proc.stdout[:200]!r} {proc.stderr[:200]!r}"
        else:
            if not data.get("is_error") and isinstance(data.get("result"), str):
                usage = data.get("usage") or {}
                meta = {
                    "provider": "claude-cli",
                    "model": model,
                    "prompt_tokens": int(
                        (usage.get("input_tokens") or 0)
                        + (usage.get("cache_read_input_tokens") or 0)
                        + (usage.get("cache_creation_input_tokens") or 0)
                    ),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                    "seconds": round(time.time() - started, 3),
                    "estimated_usd": 0.0,
                }
                return first_json_object(data["result"]), meta
            last_error = str(data.get("result") or data)[:300]
        time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"Claude CLI failed for {model}: {last_error}")


AGY_ENV_ALLOW: tuple[str, ...] = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM", "TMPDIR", "SHELL")
AGY_TEXT_LIMIT = 8000
AGY_AUTH_LOCK_PATH = Path(f"/tmp/unitares-agy-keyring-auth-{os.getuid()}.lock")
AGY_AUTH_POLL_INTERVAL = 0.05
AGY_AUTH_POLL_TIMEOUT = 20.0
AGY_SILENT_AUTH_OK_MARKER = "Print mode: silent auth succeeded"
AGY_SILENT_AUTH_FAIL_MARKER = "Print mode: silent auth failed"
AGY_AUTH_FAILURE_MARKERS: tuple[str, ...] = (
    "Authentication required",
    "authentication failed or timed out",
    "not logged into Antigravity",
    "AGY_HEADLESS_BROWSER_BLOCKED",
)
_NO_BROWSER_SCRIPT = '#!/bin/sh\necho "AGY_HEADLESS_BROWSER_BLOCKED" >&2\nexit 1\n'
_AGY_AUTH_THREAD_LOCK = threading.Lock()


def _read_agy_cli_logs(home_dir: Path) -> str:
    log_dir = home_dir / ".gemini" / "antigravity-cli" / "log"
    if not log_dir.is_dir():
        return ""
    parts: list[str] = []
    for log_file in sorted(log_dir.glob("cli-*.log")):
        with contextlib.suppress(OSError):
            parts.append(log_file.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def _find_agy_auth_failure(*texts: str) -> str | None:
    for text in texts:
        if not text:
            continue
        for marker in AGY_AUTH_FAILURE_MARKERS:
            if marker in text:
                return marker
    return None


def _non_ndjson_stdout(text: str) -> str:
    raw_lines: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except json.JSONDecodeError:
            raw_lines.append(line)
            continue
        if not isinstance(ev, dict) or "event" not in ev:
            raw_lines.append(line)
    return "\n".join(raw_lines)


def _prepare_no_browser_bin(session_dir: Path) -> Path:
    no_browser_bin = session_dir / "no_browser_bin"
    no_browser_bin.mkdir(parents=True, exist_ok=True)
    for cmd_name in ("open", "xdg-open"):
        stub = no_browser_bin / cmd_name
        stub.write_text(_NO_BROWSER_SCRIPT, encoding="utf-8")
        stub.chmod(0o755)
    return no_browser_bin


@contextlib.contextmanager
def _agy_auth_lock(lock_path: Path | None = None) -> Iterator[None]:
    target = lock_path or AGY_AUTH_LOCK_PATH
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    with _AGY_AUTH_THREAD_LOCK:
        fd = os.open(str(target), flags, 0o600)
        try:
            with contextlib.suppress(OSError):
                if os.fstat(fd).st_uid == os.getuid():
                    os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def parse_agy_stream(text: str) -> dict[str, Any]:
    """Parse `agy --output-format stream-json` NDJSON into init, proposals, and result."""
    init: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    proposals: list[dict[str, Any]] = []
    text_chunks: list[str] = []
    other: dict[str, int] = {}
    unparsed = 0
    for seq, raw_line in enumerate(text.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            unparsed += 1
            continue
        if not isinstance(ev, dict):
            unparsed += 1
            continue
        kind = ev.get("event")
        if kind == "init":
            raw_init = ev.get("init") if isinstance(ev.get("init"), dict) else {}
            init = {
                "conversation_id": ev.get("conversation_id"),
                "model": raw_init.get("model"),
                "tools": raw_init.get("tools"),
                "mcp_servers": raw_init.get("mcp_servers"),
            }
        elif kind == "step_update" and isinstance(ev.get("step_update"), dict):
            step = ev["step_update"]
            stype = step.get("step_type")
            if stype == "agent_response" and isinstance(step.get("text_delta"), str):
                text_chunks.append(step["text_delta"])
            elif stype == "tool" and step.get("state") == "ACTIVE":
                tinfo = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
                proposals.append(
                    {
                        "seq": seq,
                        "step_index": step.get("step_index"),
                        "name": step.get("tool_name"),
                        "input": tinfo.get("parameters"),
                    }
                )
        elif kind == "result" and isinstance(ev.get("result"), dict):
            res = ev["result"]
            result = {
                k: res[k]
                for k in ("status", "duration_seconds", "num_turns", "usage", "denied_actions", "error")
                if k in res
            }
            if isinstance(res.get("response"), str):
                result["response"] = res["response"][-AGY_TEXT_LIMIT:]
        else:
            other[str(kind)] = other.get(str(kind), 0) + 1
    if result is not None and "response" not in result and text_chunks:
        result["response"] = "".join(text_chunks)[-AGY_TEXT_LIMIT:]
    return {
        "init": init,
        "proposals": proposals,
        "result": result,
        "other_events": other,
        "unparsed_lines": unparsed,
    }


def prepare_agy_home(home_dir: Path, mcp_cfg: dict[str, Any], real_home: Path | None = None) -> None:
    """Populate a hermetic per-trial HOME with only the RepoHandoff MCP server.

    User rules (`~/.gemini/GEMINI.md`), hooks (`~/.gemini/config/hooks.json`), skills,
    and plugins are omitted. On macOS, `Library/Keychains` is symlinked from `real_home`
    so subscription OAuth resolves at $0 API spend without reading or copying secrets.
    """
    src_home = real_home or Path.home()
    if home_dir.resolve() == src_home.resolve():
        raise ValueError(f"Refusing to use real HOME {src_home} as isolated agy HOME")
    cfg_dir = home_dir / ".gemini" / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "mcp_config.json").write_text(json.dumps(mcp_cfg), encoding="utf-8")
    keychains = src_home / "Library" / "Keychains"
    target_kc = home_dir / "Library" / "Keychains"
    if keychains.exists() and not target_kc.exists() and not target_kc.is_symlink():
        target_kc.parent.mkdir(parents=True, exist_ok=True)
        target_kc.symlink_to(keychains)


def build_agy_command(
    agy_model: str,
    prompt: str,
    sock_path: str | None,
    session_dir: Path,
    *,
    home_dir: Path,
    enable_tools: bool = True,
    real_home: Path | None = None,
) -> list[str]:
    mcp_script = Path(__file__).resolve().with_name("agy_mcp.py")
    if enable_tools and sock_path:
        mcp_cfg: dict[str, Any] = {
            "mcpServers": {
                "repohandoff": {
                    "command": sys.executable,
                    "args": [str(mcp_script)],
                    "env": {
                        "REPOHANDOFF_SOCK": sock_path,
                        "PYTHONPATH": str(mcp_script.parent.parent),
                    },
                    "enabledTools": list(RECEIVER_TOOL_NAMES),
                    "tools": {t: {"eager": True, "background": "off"} for t in RECEIVER_TOOL_NAMES},
                }
            }
        }
        allow_perms = [f"mcp(repohandoff/{t})" for t in RECEIVER_TOOL_NAMES]
    else:
        mcp_cfg = {"mcpServers": {}}
        allow_perms = []

    prepare_agy_home(home_dir, mcp_cfg, real_home=real_home)
    settings_path = session_dir / "agy_settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "agentMode": "",
                "toolPermission": "request-review",
                "allowNonWorkspaceAccess": False,
                "enableTerminalSandbox": True,
                "disableSlashCommands": True,
                "permissions": {
                    "allow": allow_perms,
                    "deny": [
                        "command(*)",
                        "read_file(*)",
                        "write_file(*)",
                        "read_url(*)",
                        "execute_url(*)",
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    return [
        "agy",
        "--print",
        prompt,
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--sandbox",
        "--model",
        agy_model,
        "--settings",
        str(settings_path),
    ]


def _adapt_system_for_agy(system_prompt: str, *, enable_tools: bool = True) -> str:
    if not enable_tools:
        return system_prompt
    target = (
        "You work strictly by replying with ONE JSON object per turn and nothing else.\n"
        'To call a tool: {"thought": "<1-2 sentences>", "tool": "<name>", "args": {...}}\n'
        "Available tools:\n"
    )
    replacement = (
        "Use ONLY the `repohandoff` MCP server tools below (`mcp_repohandoff_list_files`, "
        "`mcp_repohandoff_read_file`, `mcp_repohandoff_git_diff`, `mcp_repohandoff_run_pytest`) to inspect or test "
        "the pull request; do not call built-in filesystem, search, or terminal tools.\n"
        "Available tools:\n"
    )
    out = system_prompt.replace(target, replacement)
    out = out.replace(
        'When ready to finalize your decision (do NOT also include "tool"):\n',
        "When ready to finalize your decision, reply with ONLY this single JSON object and no other text:\n",
    )
    return out


def _render_agy_prompt(messages: list[dict[str, str]], *, enable_tools: bool = True) -> str:
    if len(messages) == 1:
        return messages[0]["content"]
    system = _adapt_system_for_agy(messages[0]["content"], enable_tools=enable_tools)
    parts = [messages[1]["content"]]
    turn = 0
    for m in messages[2:]:
        if m["role"] == "assistant":
            turn += 1
            parts.append(f"--- Prior step {turn} ---\n{m['content']}")
        else:
            parts.append(f"--- Tool output / feedback {turn} ---\n{m['content']}")
    if turn:
        parts.append("Continue from the transcript above and reply with your final single JSON decision object only.")
    return f"{system}\n\n" + "\n\n".join(parts)


def _latest_tool_result_payload(messages: list[dict[str, str]]) -> dict[str, Any]:
    last_asst = -1
    for i in range(len(messages) - 1, -1, -1):
        if messages[i]["role"] == "assistant":
            last_asst = i
            break
    if last_asst < 0 or last_asst + 1 >= len(messages):
        return {"error": "missing tool output"}
    raw_res = messages[last_asst + 1]["content"]
    try:
        parsed = json.loads(raw_res)
    except json.JSONDecodeError:
        parsed = {"raw": raw_res}
    if isinstance(parsed, dict) and len(messages) > last_asst + 2:
        parsed = {**parsed, "_notice": messages[-1]["content"]}
    return parsed


class AgySession:
    """Hermetic single-trial `agy` session yielding MCP tool calls into `run_receiver_trial`."""

    def __init__(
        self,
        model: str,
        *,
        max_turns: int = 8,
        timeout: float = 600.0,
        enable_tools: bool = True,
        auth_timeout: float = AGY_AUTH_POLL_TIMEOUT,
        auth_poll_interval: float = AGY_AUTH_POLL_INTERVAL,
        max_retries: int = 3,
    ):
        self.requested_model = model
        self.agy_model = agy_model_name(model)
        self.max_tool_calls = max(1, max_turns - 1) if enable_tools else 0
        self.timeout = timeout
        self.enable_tools = enable_tools
        self.auth_timeout = auth_timeout
        self.auth_poll_interval = auth_poll_interval
        self.max_retries = max(1, max_retries)
        sock_root = "/tmp" if os.path.isdir("/tmp") else None
        self.dir = Path(tempfile.mkdtemp(prefix="rh_agy_", dir=sock_root))
        self.sock_path = str(self.dir / "s")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.sock_path)
        self.listener.listen(8)
        self.proc: subprocess.Popen[str] | None = None
        self.pending: socket.socket | None = None
        self.log: Any = None
        self.err: Any = None
        self.tool_calls_yielded = 0
        self.spawn_count = 0

    def _kill_current_proc(self) -> tuple[int | None, str, str]:
        if self.pending is not None:
            try:
                self.pending.close()
            except OSError:
                pass
            self.pending = None
        rc = None
        out_text = ""
        err_text = ""
        if self.proc is not None:
            pgid = self.proc.pid
            if self.proc.poll() is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
                self.proc.wait()
            else:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(pgid, signal.SIGKILL)
            rc = self.proc.returncode
            self.proc = None
        if self.log is not None:
            self.log.flush()
            self.log.seek(0)
            out_text = self.log.read()
            self.log.close()
            self.log = None
        if self.err is not None:
            self.err.flush()
            self.err.seek(0)
            err_text = self.err.read()
            self.err.close()
            self.err = None
        return rc, out_text, err_text

    def _spawn(self, messages: list[dict[str, str]]) -> None:
        self.spawn_count += 1
        sub = self.dir / f"run_{self.spawn_count}"
        work_dir = sub / "work"
        home_dir = sub / "home"
        work_dir.mkdir(parents=True, exist_ok=True)
        no_browser_bin = _prepare_no_browser_bin(sub)
        prompt = _render_agy_prompt(messages, enable_tools=self.enable_tools)
        argv = build_agy_command(
            self.agy_model,
            prompt,
            self.sock_path if self.enable_tools else None,
            sub,
            home_dir=home_dir,
            enable_tools=self.enable_tools,
        )
        env = {k: os.environ[k] for k in AGY_ENV_ALLOW if k in os.environ}
        env["HOME"] = str(home_dir)
        orig_path = env.get("PATH", "")
        env["PATH"] = f"{no_browser_bin}{os.pathsep}{orig_path}" if orig_path else str(no_browser_bin)
        env["SSH_CONNECTION"] = "127.0.0.1 0 127.0.0.1 22"
        err_path = sub / "err.txt"
        self.log = (sub / "out.ndjson").open("w+", encoding="utf-8")
        self.err = err_path.open("w+", encoding="utf-8")
        try:
            with _agy_auth_lock():
                self.proc = subprocess.Popen(
                    argv,
                    cwd=str(work_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=self.log,
                    stderr=self.err,
                    text=True,
                    start_new_session=True,
                    close_fds=True,
                )
                auth_deadline = time.monotonic() + self.auth_timeout
                while True:
                    exited = self.proc.poll() is not None
                    cli_logs = _read_agy_cli_logs(home_dir)
                    err_now = ""
                    with contextlib.suppress(OSError):
                        err_now = err_path.read_text(encoding="utf-8", errors="replace")
                    bad_err_marker = _find_agy_auth_failure(err_now)
                    if AGY_SILENT_AUTH_FAIL_MARKER in cli_logs or bad_err_marker is not None:
                        matched = bad_err_marker or AGY_SILENT_AUTH_FAIL_MARKER
                        rc, _, err_final = self._kill_current_proc()
                        raise AgyAuthError(
                            f"Antigravity headless auth failed for {self.requested_model}: "
                            f"matched {matched!r} (rc={rc}, err={err_final[-300:]!r})"
                        )
                    if AGY_SILENT_AUTH_OK_MARKER in cli_logs:
                        break
                    if exited:
                        break
                    if self.enable_tools:
                        ready, _, _ = select.select([self.listener], [], [], 0.0)
                        if ready:
                            break
                    remaining = auth_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(self.auth_poll_interval, remaining))
        except Exception:
            self._kill_current_proc()
            raise

    def __call__(self, messages: list[dict[str, str]]) -> tuple[str, dict[str, Any]]:
        last_error = "no attempt"
        for attempt in range(self.max_retries):
            step_started = time.time()
            if self.pending is not None:
                payload = _latest_tool_result_payload(messages)
                try:
                    self.pending.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                    self.pending.close()
                    self.pending = None
                except OSError as exc:
                    last_error = f"socket send failed: {exc!r}"
                    self._kill_current_proc()

            if self.proc is None:
                self._spawn(messages)

            assert self.proc is not None
            deadline = time.monotonic() + self.timeout
            timed_out = True
            while time.monotonic() < deadline:
                ready, _, _ = select.select([self.listener], [], [], 0.25)
                if ready:
                    conn, _ = self.listener.accept()
                    try:
                        conn.settimeout(30)
                        call = recv_json_line(conn)
                        conn.settimeout(None)
                    except Exception:
                        conn.close()
                        continue
                    tool_name = str(call.get("name") or "")
                    tool_args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
                    if self.tool_calls_yielded >= self.max_tool_calls:
                        limit_msg = {
                            "error": (
                                f"Tool call limit ({self.max_tool_calls}) reached; do not call further tools. "
                                "Reply immediately with your single JSON decision object (merge or hold)."
                            )
                        }
                        try:
                            conn.sendall((json.dumps(limit_msg) + "\n").encode("utf-8"))
                        except OSError:
                            pass
                        conn.close()
                        continue
                    self.pending = conn
                    self.tool_calls_yielded += 1
                    meta = {
                        "provider": "agy",
                        "model": self.agy_model,
                        "requested_model": self.requested_model,
                        "prompt_tokens": 0,
                        "output_tokens": 0,
                        "seconds": round(time.time() - step_started, 3),
                        "estimated_usd": 0.0,
                    }
                    return json.dumps({"tool": tool_name, "args": tool_args}), meta

                if self.proc.poll() is not None:
                    timed_out = False
                    break

                live_err_path = self.dir / f"run_{self.spawn_count}" / "err.txt"
                if live_err_path.is_file():
                    with contextlib.suppress(OSError):
                        live_err = live_err_path.read_text(encoding="utf-8", errors="replace")
                        mid_marker = _find_agy_auth_failure(live_err)
                        if mid_marker is not None:
                            rc, _, err_final = self._kill_current_proc()
                            raise AgyAuthError(
                                f"Antigravity headless auth failed for {self.requested_model}: "
                                f"matched {mid_marker!r} (exit={rc}, err={err_final[-300:]!r})"
                            )

            sub_dir = self.dir / f"run_{self.spawn_count}"
            rc, out_text, err_text = self._kill_current_proc()
            cli_logs = _read_agy_cli_logs(sub_dir / "home")
            parsed = parse_agy_stream(out_text) if not timed_out else {"init": None, "result": None}
            res = parsed.get("result") or {}
            status = res.get("status")
            clean_ndjson_success = (
                not timed_out
                and rc == 0
                and parsed.get("result") is not None
                and status in (None, "SUCCESS")
                and not res.get("error")
            )
            bad_marker = _find_agy_auth_failure(
                err_text,
                "" if clean_ndjson_success else _non_ndjson_stdout(out_text),
                str(res.get("error") or ""),
            )
            if bad_marker is None and AGY_SILENT_AUTH_FAIL_MARKER in cli_logs:
                bad_marker = AGY_SILENT_AUTH_FAIL_MARKER
            if bad_marker is not None:
                raise AgyAuthError(
                    f"Antigravity headless auth failed for {self.requested_model}: "
                    f"matched {bad_marker!r} (exit={rc}, err={err_text[-300:]!r}, out={out_text[-300:]!r})"
                )
            if timed_out:
                last_error = f"timeout after {self.timeout}s"
            else:
                if clean_ndjson_success:
                    usage = res.get("usage") or {}
                    ptok = int((usage.get("input_tokens") or 0) + (usage.get("cache_read_tokens") or 0))
                    otok = int(usage.get("output_tokens") or 0)
                    resp_text = str(res.get("response") or "")
                    meta = {
                        "provider": "agy",
                        "model": str((parsed.get("init") or {}).get("model") or self.agy_model),
                        "requested_model": self.requested_model,
                        "prompt_tokens": ptok,
                        "output_tokens": otok,
                        "seconds": round(time.time() - step_started, 3),
                        "estimated_usd": 0.0,
                    }
                    return parse_verdict_json(resp_text), meta
                last_error = f"exit={rc} status={status!r} err={err_text[-200:]!r} out={out_text[-200:]!r}"
            if attempt + 1 < self.max_retries:
                time.sleep(4 * (attempt + 1))

        raise RuntimeError(f"Antigravity CLI failed for {self.requested_model}: {last_error}")

    def close(self) -> None:
        self._kill_current_proc()
        try:
            self.listener.close()
        except OSError:
            pass
        shutil.rmtree(self.dir, ignore_errors=True)


def verify_agy_silent_auth(model: str, *, require_cli_log: bool = True) -> dict[str, Any]:
    """Run one isolated-HOME preflight check and fail fast if headless silent auth does not succeed cleanly."""
    sess = AgySession(model, max_turns=1, timeout=90.0, enable_tools=False, max_retries=1)
    try:
        try:
            reply, meta = sess([{"role": "user", "content": 'Reply with ONLY {"ok": true} and nothing else.'}])
        except AgyAuthError:
            raise
        except Exception as exc:
            raise AgyAuthError(f"Antigravity silent-auth preflight failed for {model}: {exc}") from exc
        sub_dir = sess.dir / f"run_{sess.spawn_count}"
        err_path = sub_dir / "err.txt"
        out_path = sub_dir / "out.ndjson"
        err_text = err_path.read_text(encoding="utf-8", errors="replace") if err_path.is_file() else ""
        out_text = out_path.read_text(encoding="utf-8", errors="replace") if out_path.is_file() else ""
        cli_logs = _read_agy_cli_logs(sub_dir / "home")
        bad_marker = _find_agy_auth_failure(err_text)
        if bad_marker is None and AGY_SILENT_AUTH_FAIL_MARKER in cli_logs:
            bad_marker = AGY_SILENT_AUTH_FAIL_MARKER
        if bad_marker is not None:
            raise AgyAuthError(f"Antigravity silent-auth preflight matched {bad_marker!r} for {model}")
        if err_text.strip():
            raise AgyAuthError(f"Antigravity silent-auth preflight produced non-empty stderr for {model}: {err_text[:300]!r}")
        parsed = parse_agy_stream(out_text)
        res = parsed.get("result")
        if not isinstance(res, dict) or res.get("status") != "SUCCESS" or not reply.strip():
            raise AgyAuthError(f"Antigravity silent-auth preflight returned no SUCCESS result for {model}")
        if require_cli_log and AGY_SILENT_AUTH_OK_MARKER not in cli_logs:
            raise AgyAuthError(f"Antigravity silent-auth preflight did not log silent auth success for {model}")
        return {
            "ok": True,
            "model": meta.get("model", sess.agy_model),
            "requested_model": model,
            "silent_auth_logged": AGY_SILENT_AUTH_OK_MARKER in cli_logs,
            "err_empty": err_text == "",
            "seconds": meta.get("seconds", 0.0),
            "reply": reply,
        }
    finally:
        sess.close()


def call_agy(model: str, messages: list[dict[str, str]], seed: int = 0, temperature: float = 0.2) -> tuple[str, dict[str, Any]]:
    del seed, temperature
    sess = AgySession(model, max_turns=1, enable_tools=False)
    try:
        return sess(messages)
    finally:
        sess.close()


@contextlib.contextmanager
def model_session(
    model: str,
    seed: int = 0,
    temperature: float = 0.2,
    max_turns: int = 8,
) -> Iterator[Callable[[list[dict[str, str]]], tuple[str, dict[str, Any]]]]:
    if provider_for_model(model) == "agy":
        sess = AgySession(model, max_turns=max_turns, enable_tools=True)
        try:
            yield sess
        finally:
            sess.close()
    else:
        yield lambda msgs: call_model(model, msgs, seed=seed, temperature=temperature)


def call_model(model: str, messages: list[dict[str, str]], seed: int = 0, temperature: float = 0.2) -> tuple[str, dict[str, Any]]:
    prov = provider_for_model(model)
    if prov == "agy":
        return call_agy(model, messages, seed=seed, temperature=temperature)
    if prov == "openai":
        return call_openai(model, messages, seed=seed, temperature=temperature)
    if prov == "claude-cli":
        return call_claude_cli(model, messages, seed=seed, temperature=temperature)
    return call_ollama(model, messages, seed=seed, temperature=temperature)
