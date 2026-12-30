"""Per-call receipts and conservative spend reservations for the paired follow-up."""
from __future__ import annotations

import fcntl
import json
import math
import os
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from decimal import Decimal
from pathlib import Path

from . import backends
from .factorial import MODELS

LIMIT = 24_576
# The approved addition applies to the combined paid providers in the existing ledger.
STUDY_LEDGER_CAP = Decimal("13.648004") + Decimal("6.35")
# Use the greater of the project rate and the published Standard rate for each
# component, without cached-input discounts. Values are USD / million tokens.
RATES = {"gpt-6-luna": (0.80, 3.20), "gpt-5.4-nano": (0.25, 1.25)}


def cost(model, prompt, completion):
    i, o = RATES[model]
    return math.ceil(prompt * i + completion * o) / 1_000_000


def journal(path, event, *, admit=False):
    # All experiment workers use the same pre-existing project ledger.
    with Path(path).open("r+", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        if admit:
            spent = sum((json.loads(line, parse_float=Decimal)["estimated_usd"] for line in log if line.strip()), Decimal(0))
            cap = min(STUDY_LEDGER_CAP, Decimal(str(backends.MAX_OPENAI_USD)))
            reserve = Decimal(str(event["estimated_usd"]))
            if not spent.is_finite() or spent < 0 or not reserve.is_finite() or reserve <= 0 or spent + reserve > cap:
                raise backends.BudgetExceededError("Remaining project budget cannot cover this request")
        log.seek(0, os.SEEK_END)
        log.write(json.dumps(event) + "\n")
        log.flush()
        os.fsync(log.fileno())


def openai_call(model, messages, seed, temperature, ledger, trial, turn):
    snapshot = MODELS[model]
    body = {"model": snapshot, "messages": messages, "seed": seed,
            "service_tier": "default", "response_format": {"type": "json_object"},
            "max_completion_tokens": LIMIT, "temperature": temperature}
    headers = {"Authorization": "Bearer " + backends.load_openai_api_key(), "Content-Type": "application/json"}
    # One token per serialized UTF-8 byte, plus generous message framing overhead.
    prompt_bound = len(json.dumps(body, ensure_ascii=True).encode()) + 1024 + 64 * len(messages)
    reserve = cost(model, prompt_bound, LIMIT)
    ticket = {"trial_id": trial, "turn": turn, "request_id": uuid.uuid4().hex, "provider": "openai", "requested_model": model, "model": snapshot}
    journal(ledger, {**ticket, "entry": "reservation", "estimated_usd": reserve}, admit=True)
    for _ in range(2):
        req = urllib.request.Request(backends.OPENAI_CHAT_URL, data=json.dumps(body).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=180, context=backends._ssl_context()) as resp:
                data = json.load(resp)
        except urllib.error.HTTPError as exc:
            error = json.loads(exc.read()).get("error", {})
            if exc.code == 400 and "temperature" in body and error.get("param") == "temperature":
                del body["temperature"]
                continue
            # A provider error can follow billable generation (e.g. an output limit).
            # With no usage receipt, the full prior reservation remains on the ledger.
            journal(ledger, {**ticket, "entry": "uncertain_charge_retained",
                             "http_status": exc.code, "estimated_usd": 0.0})
            raise RuntimeError(f"OpenAI rejected request: HTTP {exc.code} ({error.get('code')})") from None
        break
    usage = data["usage"]
    pt, ot = int(usage["prompt_tokens"]), int(usage["completion_tokens"])
    if pt < 0 or ot < 0 or pt > prompt_bound or ot > LIMIT:
        raise ValueError("Unexpected billable usage; retained reservation for reconciliation")
    charged = cost(model, pt, ot)
    meta = {**ticket, "model": data["model"], "fingerprint": data.get("system_fingerprint"),
            "temperature": body.get("temperature"), "seed": seed, "completion_limit": LIMIT,
            "prompt_tokens": pt, "output_tokens": ot, "estimated_usd": charged}
    journal(ledger, {**meta, "entry": "settled", "billable_upper_usd": charged,
                     "estimated_usd": round(charged - reserve, 6)})
    if data["model"] != snapshot:
        raise RuntimeError("OpenAI returned a different model snapshot")
    return backends.first_json_object(data["choices"][0]["message"]["content"] or ""), meta


def ollama_call(model, messages, seed, temperature):
    body = {"model": model, "messages": messages, "stream": False, "think": False, "format": "json",
            "options": {"seed": seed, "temperature": temperature, "num_ctx": 8192, "num_predict": 2048}}
    req = urllib.request.Request(backends.OLLAMA_CHAT_URL, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    start = time.monotonic()
    with urllib.request.urlopen(req, timeout=300) as resp:
        result = json.load(resp)
    return backends.first_json_object(result["message"]["content"]), {
        "provider": "ollama", "model": result["model"], "digest": MODELS[model],
        "seed": seed, "temperature": temperature, "seconds": round(time.monotonic() - start, 3),
        "prompt_tokens": result["prompt_eval_count"], "output_tokens": result["eval_count"], "estimated_usd": 0,
    }

def claude_call(model, messages, *, trial, turn, ledger=None):
    system, prompt = backends._render_cli_prompt(messages)
    flags = ["--max-turns", "1"]
    ticket = {"request_id": uuid.uuid4().hex, "provider": "anthropic", "model": model,
              "trial_id": trial, "turn": turn}
    if ledger is not None:
        # The CLI checks its spend limit between calls. Reserve one extra entire
        # inference at the public long-context rate, including cache writes.
        reserve = 2.0
        journal(ledger, {**ticket, "entry": "reservation", "estimated_usd": reserve}, admit=True)
        flags.extend(["--max-budget-usd", "0.02"])
    result = subprocess.run(
        ["claude", "-p", "--model", model, "--setting-sources", "local", *flags,
         "--system-prompt", system, "--tools", "", "--no-session-persistence", "--output-format", "json", prompt],
        cwd=backends._EMPTY_DIR, stdin=subprocess.DEVNULL, capture_output=True, timeout=180, text=True,
    )
    if result.returncode:
        raise RuntimeError(f"Claude CLI exited {result.returncode}")
    data = json.loads(result.stdout)
    if data.get("is_error") or not isinstance(data.get("result"), str):
        raise RuntimeError("Claude CLI did not return an inference")
    charged = 0
    if ledger is not None:
        charged = float(data["total_cost_usd"])
        if not math.isfinite(charged) or not 0 < charged <= reserve:
            raise ValueError("Claude usage needs reconciliation; retaining reservation")
        journal(ledger, {**ticket, "entry": "settled", "billable_upper_usd": charged,
                         "estimated_usd": round(charged - reserve, 9)})
    actual = list(data.get("modelUsage", {}))
    if actual != [MODELS[model]]:
        raise RuntimeError("Claude CLI did not confirm the pinned model")
    usage = data["usage"]
    return backends.first_json_object(data["result"]), {
        "provider": "claude-cli", "model": actual[0], "temperature": None, "seed": None,
        "prompt_tokens": sum(usage.get(k, 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
        "output_tokens": usage["output_tokens"], "estimated_usd": charged, "request_id": ticket["request_id"],
    }
