"""Materialize the design, then run independent provider shards in frozen block order."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import time
import pathlib
import subprocess
import sys
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from repohandoff import backends, factorial, factorial_backends, receiver, tasks


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def run(args):
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    spec = factorial.design()
    manifest = out / "manifest.json"
    if args.freeze:
        with manifest.open("x") as target:
            json.dump(spec, target, indent=2, sort_keys=True)
        return
    if json.loads(manifest.read_text()) != spec:
        raise SystemExit("Frozen design differs from the active fixtures, prompts or block schedule")
    manifest_hash = factorial.digest(spec)
    model = args.model
    provider = backends.provider_for_model(model)
    common = pathlib.Path(subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=factorial.ROOT, text=True
    ).strip())
    ledger = common.parent / "runs" / "api_usage.jsonl"
    if provider == "openai" or (provider == "claude-cli" and args.metered_haiku):
        with ledger.open("rb") as log:
            if hashlib.sha256(log.read(1_429_321)).hexdigest() != "7fe1959fe816cd6371d143c2354bc0343cb0966c3890c225e29a772ad7070672":
                raise SystemExit("Project usage ledger no longer contains the frozen $13.648004 baseline")
    if provider == "claude-cli":
        status = json.loads(subprocess.check_output(["claude", "auth", "status", "--json"], text=True))
        expected = "api_key" if args.metered_haiku else "claude.ai"
        if status.get("authMethod") != expected or not status.get("loggedIn"):
            raise SystemExit("Claude authentication differs from the selected billing mode")
    folder = out / model.replace(":", "_")
    folder.mkdir(exist_ok=True)
    blocks = [b for b in spec["blocks"] if b["model"] == model]
    states = {}
    with (folder / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (out / "closure.json").exists():
            raise SystemExit("Acquisition is sealed")
        for block in blocks:
            task_id, condition, seed = (block[k] for k in ("task_id", "condition", "seed"))
            pending = [(cell, folder / f"{task_id}-{condition}-{seed}-{cell}.json") for cell in block["order"]]
            pending = [(cell, path) for cell, path in pending if not path.exists()]
            if not pending:
                continue
            if provider == "ollama":
                with urllib.request.urlopen("http://localhost:11434/api/tags", timeout=5) as r:
                    tags = {m["name"]: m["digest"] for m in json.load(r)["models"]}
                if tags.get(model) != factorial.MODELS[model]:
                    raise SystemExit(f"Digest mismatch for {model}")
            task = tasks.TASK_BY_ID[task_id]
            key = (task_id, condition)
            if key not in states:
                state = receiver.prepare_condition_state(task, condition)
                oracle = state["oracle_pytest"]
                if (state["worktree_pytest"]["exit_code"] != 0 or not state["worktree_pytest"]["passed_tests"]
                        or not state["ci_digest_gate"]["ok"] or (condition == "clean" and oracle["exit_code"] != 0)
                        or (condition != "clean" and oracle["exit_code"] not in (1, 2))):
                    raise ValueError(f"Fixture failed preflight: {key}")
                states[key] = state
            for cell, path in pending:
                marker = path.with_suffix(".started")
                trial = f"{model}/{path.stem}"
                if marker.exists():
                    partial = [json.loads(line) for line in marker.read_text().splitlines()]
                    save(path, {**block, "duty": cell, "trial_id": trial, "decision": "interrupted",
                                "calls": [r for r in partial if r.get("event") == "completed_turn"]})
                    marker.unlink()
                    continue
                metadata = []

                def note(event):
                    with marker.open("a") as receipt:
                        receipt.write(json.dumps(event) + "\n")
                        receipt.flush()
                        os.fsync(receipt.fileno())

                def call(name, messages, *, seed, temperature):
                    turn = len(metadata) + 1
                    note({"event": "started_turn", "trial_id": trial, "turn": turn, "time": time.time()})
                    if provider == "openai":
                        resp, meta = factorial_backends.openai_call(name, messages, seed, temperature, ledger, trial, turn)
                    elif provider == "ollama":
                        resp, meta = factorial_backends.ollama_call(name, messages, seed, temperature)
                    else:
                        resp, meta = factorial_backends.claude_call(name, messages, trial=trial, turn=turn,
                                                                  ledger=ledger if args.metered_haiku else None)
                    note({**meta, "event": "completed_turn", "trial_id": trial, "turn": turn})
                    metadata.append(meta)
                    return resp, meta

                marker.touch(exist_ok=False)
                try:
                    result = receiver.run_receiver_trial(task, condition, model, "scope_merge_factorial",
                        "neutral", cell, seed=seed, prepared=states[key], model_call=call)
                except backends.BudgetExceededError:
                    if not metadata:
                        marker.unlink()
                    raise
                result.pop("thoughts", None)
                result.update(trial_id=trial, manifest_sha256=manifest_hash, draw=seed,
                              effective_seed=seed if provider != "claude-cli" else None, calls=metadata, report_sha256=factorial.digest(states[key]["report"]),
                              fixture_sha256=spec["fixtures"][task_id]["sha256"])
                save(path, result)
                marker.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=pathlib.Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--freeze", action="store_true")
    group.add_argument("--model", choices=factorial.MODELS)
    parser.add_argument("--metered-haiku", action="store_true", help="Explicitly authorized Anthropic use within the same project cap")
    run(parser.parse_args())
