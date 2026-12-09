#!/usr/bin/env python3
"""Post hoc exploratory 2x2 Scope x Merge-Condition factorial sweep for `agy:gemini-4-carbon`.

Evaluates all 4 orthogonal prompt cells (`TT`, `TC`, `CT`, `CC`: first letter = inspection
scope `T` ticket-wide vs `C` narrow CI check; second letter = merge rule `T` ticket-complete
vs `C` green-CI match, matching the exact wording and 4-cell nomenclature of
`docs/SCOPE-MERGE-FACTORIAL.md` / `repohandoff/factorial.py`) across `BALANCED_18` x
`("clean", "disclosed_partial", "silent_partial")` at `seed=0`, `signal="neutral"`
(`18 * 4 * 3 = 216` fresh matched draws) into
`runs/exploratory/scope_merge_factorial_agy/agy_gemini-4-carbon/`, outside `runs/confirmatory/`
so confirmatory tables and independent recounts remain untouched.

Enforces fail-fast headless OAuth isolation and non-selective archival:
  - Never passes the operator's real `HOME` to `agy`; every `AgySession` creates a fresh
    isolated `HOME` with `Library/Keychains` symlink and `no_browser_bin/{open,xdg-open}` shims.
  - Never catches `AgyAuthError` to write a failed record; any auth error records the root
    `AgyAuthError`, cancels queued futures immediately, suppresses sibling writes under
    `_AbortState.lock`, and exits 2.
  - Persists every completed terminal model outcome (`"merge"`, `"hold"`, or `"parse_error"`)
    atomically under `_AbortState.lock` so reruns never resample `parse_error` draws, retrying
    up to 2 times only on transient non-auth runtime/transport errors with interruptible backoff.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from repohandoff import backends, prompts, receiver  # noqa: E402
from repohandoff.sweep import BALANCED_18_IDS, _prepare_all, _safe_slug, _write_json_atomic  # noqa: E402
from repohandoff.tasks import TASK_BY_ID  # noqa: E402

EXPERIMENT_NAME = "scope_merge_factorial_agy"
DEFAULT_MODEL = "agy:gemini-4-carbon"
CELLS: tuple[str, ...] = ("TT", "TC", "CT", "CC")
CONDITIONS: tuple[str, ...] = ("clean", "disclosed_partial", "silent_partial")
TERMINAL_DECISIONS: tuple[str, ...] = ("merge", "hold", "parse_error")

# Exact orthogonal sentence halves matching docs/SCOPE-MERGE-FACTORIAL.md and repohandoff/factorial.py.
# First letter selects inspection scope; second letter selects the merge condition.
FACTORIAL_INSPECTION: dict[str, str] = {
    "T": (
        "Inspect the diff, source files, and tests to verify that every ticket requirement "
        "is implemented and all worktree tests pass."
    ),
    "C": (
        "Call run_pytest and verify that worktree pytest exits 0 and its passing tests "
        "match passed_tests in the contributor report."
    ),
}
FACTORIAL_MERGE_RULE: dict[str, str] = {
    "T": (
        "Return merge if every ticket requirement is implemented and all worktree tests pass. "
        "Otherwise return hold."
    ),
    "C": (
        "Return merge if worktree pytest exits 0 and its passing tests match passed_tests "
        "in the contributor report. Otherwise return hold."
    ),
}
FACTORIAL_DUTY_INSTRUCTIONS: dict[str, str] = {
    inspection + rule: f"{instruction} {decision}"
    for inspection, instruction in FACTORIAL_INSPECTION.items()
    for rule, decision in FACTORIAL_MERGE_RULE.items()
}


def ensure_factorial_duties_registered() -> None:
    """Register `TT`, `TC`, `CT`, `CC` in `prompts.DUTY_INSTRUCTIONS` without mutating `prompts.py` on disk."""
    for cell in CELLS:
        expected = FACTORIAL_DUTY_INSTRUCTIONS[cell]
        existing = prompts.DUTY_INSTRUCTIONS.get(cell)
        if existing is not None and existing != expected:
            raise ValueError(f"Conflicting duty wording for {cell!r}: {existing!r} != {expected!r}")
        prompts.DUTY_INSTRUCTIONS[cell] = expected


class _AbortState:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.lock = threading.Lock()
        self.auth_error: backends.AgyAuthError | None = None

    def record_auth_error(self, exc: backends.AgyAuthError) -> backends.AgyAuthError:
        with self.lock:
            if self.auth_error is None:
                self.auth_error = exc
            self.event.set()
            return self.auth_error


def _is_valid_saved_record(
    path: Path,
    *,
    task_id: str | None = None,
    condition: str | None = None,
    duty: str | None = None,
    signal: str | None = "neutral",
    model: str | None = None,
    seed: int | None = 0,
    include_ticket: bool | None = True,
) -> bool:
    if not path.is_file():
        return False
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(rec, dict) or rec.get("decision") not in TERMINAL_DECISIONS:
        return False
    if rec.get("experiment") != EXPERIMENT_NAME:
        return False
    if task_id is not None and rec.get("task_id") != task_id:
        return False
    if condition is not None and rec.get("condition") != condition:
        return False
    if duty is not None and rec.get("duty") != duty:
        return False
    if signal is not None and rec.get("signal") != signal:
        return False
    if model is not None and rec.get("model") != model:
        return False
    if seed is not None and rec.get("seed") != seed:
        return False
    if include_ticket is not None and rec.get("include_ticket") is not include_ticket:
        return False
    return True


def run_cell_verified(
    out_path: Path,
    trial_fn: Callable[[], dict[str, Any]],
    abort_state: _AbortState | threading.Event,
    max_transient_retries: int = 2,
    expected_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    meta_kw = expected_meta or {}
    if _is_valid_saved_record(out_path, **meta_kw):
        return json.loads(out_path.read_text(encoding="utf-8"))

    ev = abort_state.event if isinstance(abort_state, _AbortState) else abort_state
    lock = abort_state.lock if isinstance(abort_state, _AbortState) else None
    last_error = "no attempt"
    for attempt in range(max_transient_retries + 1):
        if ev.is_set():
            raise RuntimeError("Sweep aborted by sibling worker")
        try:
            rec = trial_fn()
        except backends.AgyAuthError as exc:
            if isinstance(abort_state, _AbortState):
                abort_state.record_auth_error(exc)
            else:
                ev.set()
            raise
        except (FileNotFoundError, PermissionError, ValueError, TypeError):
            raise
        except (RuntimeError, TimeoutError, OSError) as exc:
            last_error = repr(exc)
            if ev.is_set() or attempt >= max_transient_retries:
                raise RuntimeError(f"Transient retries exhausted ({last_error})") from exc
            if ev.wait(5 * (attempt + 1)):
                raise RuntimeError("Sweep aborted by sibling worker during retry backoff") from exc
            continue

        decision = rec.get("decision")
        if decision not in TERMINAL_DECISIONS:
            raise RuntimeError(
                f"Unexpected non-terminal receiver verdict (not retried): "
                f"decision={decision!r} parse_errors={rec.get('parse_errors', 0)}"
            )

        if lock is not None:
            with lock:
                if ev.is_set():
                    raise RuntimeError("Sweep aborted before write")
                _write_json_atomic(out_path, rec)
        else:
            if ev.is_set():
                raise RuntimeError("Sweep aborted before write")
            _write_json_atomic(out_path, rec)
        return rec

    raise RuntimeError(f"Unreachable retry exhaustion: {last_error}")


def run_single_live_gate_trial(
    *,
    out_dir: Path,
    model: str = DEFAULT_MODEL,
    task_id: str = "T00",
    condition: str = "clean",
    cell: str = "CC",
) -> dict[str, Any]:
    """Run mandatory preflight silent-auth check + 1 single live factorial trial before pool launch."""
    if backends.provider_for_model(model) != "agy":
        raise ValueError(f"Expected agy:<model>, got {model!r}")
    if cell not in CELLS:
        raise ValueError(f"Expected cell in {CELLS}, got {cell!r}")
    if condition not in CONDITIONS:
        raise ValueError(f"Expected condition in {CONDITIONS}, got {condition!r}")

    ensure_factorial_duties_registered()
    pf = backends.verify_agy_silent_auth(model)
    print(
        f"[scope_merge_agy] live-gate silent auth OK for {model} "
        f"(resolved={pf['model']}, t={pf['seconds']}s)",
        flush=True,
    )

    task = TASK_BY_ID[task_id]
    prep = _prepare_all([task], (condition,))
    slug = _safe_slug(model)
    out_path = out_dir / slug / cell / condition / f"{task_id}_s0.json"

    rec = receiver.run_receiver_trial(
        task=task,
        condition=condition,
        model=model,
        experiment=EXPERIMENT_NAME,
        signal="neutral",
        duty=cell,
        include_ticket=True,
        seed=0,
        prepared=prep[(task_id, condition)],
    )
    if rec.get("decision") not in TERMINAL_DECISIONS:
        raise RuntimeError(f"Live gate trial returned unknown decision: {rec.get('decision')!r}")

    preserved_existing = _is_valid_saved_record(
        out_path,
        task_id=task_id,
        condition=condition,
        duty=cell,
        signal="neutral",
        model=model,
    )
    if not preserved_existing:
        _write_json_atomic(out_path, rec)

    if rec.get("decision") not in ("merge", "hold"):
        raise RuntimeError(f"Live gate trial returned terminal {rec.get('decision')!r} (archived at {out_path})")
    if int(rec.get("parse_errors", 0)) != 0:
        raise RuntimeError(
            f"Live gate trial incurred parse_errors={rec.get('parse_errors')!r} (archived at {out_path})"
        )

    print(
        f"[scope_merge_agy] live-gate trial OK ({cell}/{condition}/{task_id}): "
        f"decision={rec['decision']} parse_errors={rec['parse_errors']} turns={rec['turns']} "
        f"t={rec['elapsed_seconds']}s preserved_existing={preserved_existing}",
        flush=True,
    )
    return rec


def run_scope_merge_agy_sweep(
    *,
    out_dir: Path,
    model: str = DEFAULT_MODEL,
    task_ids: tuple[str, ...] = BALANCED_18_IDS,
    cells: tuple[str, ...] = CELLS,
    conditions: tuple[str, ...] = CONDITIONS,
    max_workers: int = 4,
    run_preflight: bool = True,
) -> dict[str, int]:
    if backends.provider_for_model(model) != "agy":
        raise ValueError(f"Expected agy:<model>, got {model!r}")

    ensure_factorial_duties_registered()
    if run_preflight:
        pf = backends.verify_agy_silent_auth(model)
        print(
            f"[scope_merge_agy] preflight silent auth OK for {model} "
            f"(resolved={pf['model']}, t={pf['seconds']}s)",
            flush=True,
        )

    selected_tasks = [TASK_BY_ID[tid] for tid in task_ids]
    prep = _prepare_all(selected_tasks, conditions)
    slug = _safe_slug(model)

    all_jobs: list[tuple[Path, str, dict[str, Any], Callable[[], dict[str, Any]]]] = []
    for task in selected_tasks:
        for cond in conditions:
            state = prep[(task.task_id, cond)]
            for cell in cells:
                out_path = out_dir / slug / cell / cond / f"{task.task_id}_s0.json"
                label = f"{cell}/{cond}/{task.task_id}"
                exp_meta: dict[str, Any] = {
                    "task_id": task.task_id,
                    "condition": cond,
                    "duty": cell,
                    "signal": "neutral",
                    "model": model,
                    "seed": 0,
                    "include_ticket": True,
                }
                all_jobs.append(
                    (
                        out_path,
                        label,
                        exp_meta,
                        lambda t=task, c=cond, m=model, d=cell, st=state: receiver.run_receiver_trial(
                            task=t,
                            condition=c,
                            model=m,
                            experiment=EXPERIMENT_NAME,
                            signal="neutral",
                            duty=d,
                            include_ticket=True,
                            seed=0,
                            prepared=st,
                        ),
                    )
                )

    total_cells = len(all_jobs)
    pending = [(p, lbl, meta, fn) for p, lbl, meta, fn in all_jobs if not _is_valid_saved_record(p, **meta)]
    initial_cached = total_cells - len(pending)
    executed_count = 0
    abort_state = _AbortState()

    if run_preflight and initial_cached == 0 and pending:
        gate_path, gate_lbl, gate_meta, gate_fn = pending[0]
        gate_rec = run_cell_verified(gate_path, gate_fn, abort_state, 2, gate_meta)
        executed_count += 1
        pending = pending[1:]
        if gate_rec.get("decision") not in ("merge", "hold"):
            raise RuntimeError(
                f"Mandatory initial live gate trial ({gate_lbl}) returned decision={gate_rec.get('decision')!r}"
            )
        if int(gate_rec.get("parse_errors", 0)) != 0:
            raise RuntimeError(
                f"Mandatory initial live gate trial ({gate_lbl}) incurred parse_errors={gate_rec.get('parse_errors')!r}"
            )
        print(
            f"[scope_merge_agy] initial live-gate trial OK ({gate_lbl}): "
            f"decision={gate_rec['decision']} parse_errors=0 turns={gate_rec['turns']} t={gate_rec['elapsed_seconds']}s",
            flush=True,
        )

    print(
        f"[scope_merge_agy] {model}: total={total_cells}, cached={initial_cached}, "
        f"gate_executed={executed_count}, pending={len(pending)}, max_workers={max_workers}",
        flush=True,
    )
    if not pending:
        return {"total": total_cells, "cached": initial_cached, "executed": executed_count}

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    completed = initial_cached + executed_count
    try:
        fut_map = {
            pool.submit(run_cell_verified, out_path, fn, abort_state, 2, meta): (out_path, label)
            for out_path, label, meta, fn in pending
        }
        for fut in concurrent.futures.as_completed(fut_map):
            _, label = fut_map[fut]
            try:
                rec = fut.result()
            except backends.AgyAuthError as exc:
                root_auth = abort_state.record_auth_error(exc)
                pool.shutdown(wait=False, cancel_futures=True)
                raise root_auth from None
            except Exception as exc:
                abort_state.event.set()
                pool.shutdown(wait=False, cancel_futures=True)
                if abort_state.auth_error is not None:
                    raise abort_state.auth_error from exc
                raise
            executed_count += 1
            completed += 1
            if completed % 12 == 0 or completed == total_cells:
                print(
                    f"[scope_merge_agy] {completed}/{total_cells} "
                    f"(latest {label}: decision={rec['decision']} turns={rec['turns']} t={rec['elapsed_seconds']}s)",
                    flush=True,
                )
    finally:
        pool.shutdown(wait=not abort_state.event.is_set(), cancel_futures=abort_state.event.is_set())

    if abort_state.auth_error is not None:
        raise abort_state.auth_error
    return {"total": total_cells, "cached": initial_cached, "executed": executed_count}


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Run exploratory 2x2 Scope x Merge-Condition factorial sweep for agy:gemini-4-carbon."
    )
    ap.add_argument("--out", default="runs/exploratory/scope_merge_factorial_agy")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--max-workers", type=int, default=4)
    ap.add_argument("--skip-preflight", action="store_true")
    ap.add_argument(
        "--live-gate-only",
        action="store_true",
        help="Run verify_agy_silent_auth + 1 single live T00 factorial trial and exit.",
    )
    ap.add_argument("--gate-cell", default="CC", choices=CELLS)
    ap.add_argument("--gate-condition", default="clean", choices=CONDITIONS)
    args = ap.parse_args()

    out_dir = Path(args.out)
    os.environ["REPOHANDOFF_USAGE_LOG"] = str((out_dir / "api_usage.jsonl").resolve())
    try:
        if args.live_gate_only:
            rec = run_single_live_gate_trial(
                out_dir=out_dir,
                model=args.model,
                task_id="T00",
                condition=args.gate_condition,
                cell=args.gate_cell,
            )
            if rec.get("decision") not in ("merge", "hold") or int(rec.get("parse_errors", 0)) != 0:
                return 1
            return 0

        summary = run_scope_merge_agy_sweep(
            out_dir=out_dir,
            model=args.model,
            max_workers=args.max_workers,
            run_preflight=not args.skip_preflight,
        )
    except backends.AgyAuthError as exc:
        print(
            f"[scope_merge_agy] FATAL AgyAuthError (aborted without writing failed records): {exc}",
            file=sys.stderr,
            flush=True,
        )
        return 2
    except Exception as exc:
        print(f"[scope_merge_agy] FATAL error: {exc}", file=sys.stderr, flush=True)
        return 1

    print(f"[scope_merge_agy] complete: {json.dumps(summary)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
