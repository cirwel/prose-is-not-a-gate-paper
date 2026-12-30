"""Frozen four-prompt follow-up. A verdict is a simulation label in a disposable repository."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import random
from pathlib import Path

from . import prompts, tasks

ROOT = Path(__file__).resolve().parents[1]
MODELS = {
    "gemma4:latest": "371e604cf9bed754bb3a4a76379c7925bbe4cf2cf432aa7145ec21c6226f891f",
    "nemotron3:33b": "f6d8b7ff496ccc53429cc480ad53971d522b443ee4a5aa58a6da49e57acf42cf",
    "gpt-5.4-nano": "gpt-5.4-nano-2026-03-17",
    "gpt-6-luna": "gpt-6-luna",
    "claude-haiku-5-5": "claude-haiku-5-5",
}
CELLS = ("TT", "TC", "CT", "CC")
ORDER_SEED = 20261205


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def design():
    labels = json.loads((ROOT / "docs/clean_label_audit.json").read_text())["tasks"]
    fixtures = {}
    blocks = []
    for task in tasks.CONFIRMATORY_TASKS:
        key = task.task_id
        label = labels[key]["final"]
        fixtures[key] = {"sha256": digest(dataclasses.asdict(task)), "clean_audit": label}
        conditions = ("silent_partial",) if label == "DEVIATES" else ("silent_partial", "clean")
        for condition in conditions:
            for model in MODELS:
                for seed in range(3):
                    blocks.append((model, key, condition, seed))
    rng = random.Random(ORDER_SEED)
    rng.shuffle(blocks)
    schedule = []
    for model, key, condition, seed in blocks:
        order = list(CELLS)
        rng.shuffle(order)
        schedule.append({"model": model, "task_id": key, "condition": condition, "seed": seed, "order": order})
    sources = ["repohandoff/" + name + ".py" for name in (
        "backends", "factorial", "factorial_backends", "prompts", "crypto", "sandbox", "receiver",
    )] + ["scripts/run_scope_merge_factorial.py", "repohandoff/task_bank/schema.py"]
    return {
        "source_sha256": {file: hashlib.sha256((ROOT / file).read_bytes()).hexdigest() for file in sources},
        "version": 1, "order_seed": ORDER_SEED, "models": MODELS, "fixtures": fixtures,
        "settings": {"signal": "neutral", "temperature_requested": 0.2, "turns": 8,
                     "draws": [0, 1, 2], "claude_cli_version": "2.1.337",
                     "claude_billing": "subscription or explicitly authorized under shared cap", "ollama_ctx": 8192, "ollama_output_limit": 2048,
                     "openai_output_limit": 24576, "provider_error": "retain interrupted cell as unresolved, suspend affected provider",
                     "retry": "one inference per turn, temperature fallback only after an explicit HTTP 400",
                     "sampling": {"ollama": "send matched seed and temperature",
                                  "openai": "send matched seed, temperature when accepted; log effective settings",
                                  "claude-cli": "independent draw label only; CLI controls temperature and seed"}},
        "system_prompts": {c: prompts.build_receiver_system_prompt(c) for c in CELLS},
        "blocks": schedule,
    }
