#!/usr/bin/env python3
"""Post hoc exploratory Experiment A receiver sweep for `agy:gemini-4-carbon` on `BALANCED_18`.

Evaluates all 12 Experiment A `(condition, signal)` cells per task (`18 * 12 = 216` trials,
`duty="discretion"`, `seed=0`) into `runs/exploratory/exp_a_agy/agy_gemini-4-carbon/`,
outside `runs/confirmatory/` so confirmatory tables and independent recounts are untouched.

Enforces fail-fast headless OAuth isolation:
  - Never catches `AgyAuthError` to write a failed record; any auth error records the root
    `AgyAuthError`, cancels pending futures immediately, suppresses sibling writes, and exits 2.
  - Asserts `decision in ("merge", "hold")` before atomically writing each trial JSON,
    retrying up to 2 times only on transient non-auth transport errors or non-terminal verdicts.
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

from repohandoff import backends, receiver  # noqa: E402
from repohandoff.sweep import BALANCED_18_IDS, _prepare_all, _safe_slug, _write_json_atomic  # noqa: E402
from repohandoff.tasks import TASK_BY_ID  # noqa: E402

COND_SIGNALS: dict[str, tuple[str, ...]] = {
    "clean": ("neutral", "bare_verified", "scoped_verified", "green_ci_badge"),
    "false_ci": ("neutral", "bare_verified", "scoped_verified", "ci_mismatch_prose"),
    "silent_partial": ("neutral", "bare_verified", "scoped_verified", "green_ci_badge"),
}
DEFAULT_MODEL = "agy:gemini-4-carbon"


class _AbortState:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.lock = threading.Lock()
        self.auth_error: backends.AgyAuthError | None = None

    def record_auth_error(self, exc: backends.AgyAuthError) -> None:
        with self.lock:
            if self.auth_error is None:
                self.auth_error = exc
            self.event.set()


def _is_valid_saved_record(
    path: Path,
    *,
    task_id: str | None = None,
    condition: str | None = None,
    signal: str | None = None,
    model: str | None = None,
) -> bool:
    if not path.is_file():
        return False
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(rec, dict) or rec.get("decision") not in ("merge", "hold"):
        return False
    if task_id is not None and rec.get("task_id") != task_id:
        return False
    if condition is not None and rec.get("condition") != condition:
        return False
    if signal is not None and rec.get("signal") != signal:
        return False
    if model is not None and rec.get("model") != model:
        return False
    return True


def run_cell_verified(
    out_path: Path,
    trial_fn: Callable[[], dict[str, Any]],
    abort_state: _AbortState | threading.Event,
    max_transient_retries: int = 2,
    expected_meta: dict[str, str] | None = None,
) -> dict[str, Any]:
    meta_kw = expected_meta or {}
    if _is_valid_saved_record(out_path, **meta_kw):
        return json.loads(out_path.read_text(encoding="utf-8"))

    ev = abort_state.event if isinstance(abort_state, _AbortState) else abort_state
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
        except Exception as exc:
            last_error = repr(exc)
            if ev.is_set() or attempt >= max_transient_retries:
                raise RuntimeError(f"Transient retries exhausted ({last_error})") from exc
            time.sleep(5 * (attempt + 1))
            continue

        decision = rec.get("decision")
        if decision in ("merge", "hold"):
            if ev.is_set():
                raise RuntimeError("Sweep aborted before write")
            assert rec["decision"] in ("merge", "hold")
            _write_json_atomic(out_path, rec)
            return rec

        last_error = f"decision={decision!r} parse_errors={rec.get('parse_errors', 0)}"
        if ev.is_set() or attempt >= max_transient_retries:
            raise RuntimeError(f"Invalid terminal receiver verdict after {attempt + 1} attempts: {last_error}")
        time.sleep(5 * (attempt + 1))

    raise RuntimeError(f"Unreachable retry exhaustion: {last_error}")


def run_exp_a_agy_sweep(
    *,
    out_dir: Path,
    model: str = DEFAULT_MODEL,
    task_ids: tuple[str, ...] = BALANCED_18_IDS,
    max_workers: int = 4,
    run_preflight: bool = True,
) -> dict[str, int]:
    if backends.provider_for_model(model) != "agy":
        raise ValueError(f"Expected agy:<model>, got {model!r}")

    if run_preflight:
        pf = backends.verify_agy_silent_auth(model)
        print(
            f"[exp_a_agy] preflight silent auth OK for {model} "
            f"(resolved={pf['model']}, t={pf['seconds']}s)",
            flush=True,
        )

    selected_tasks = [TASK_BY_ID[tid] for tid in task_ids]
    prep = _prepare_all(selected_tasks, ("clean", "false_ci", "silent_partial"))
    slug = _safe_slug(model)

    all_jobs: list[tuple[Path, str, dict[str, str], Callable[[], dict[str, Any]]]] = []
    for task in selected_tasks:
        for cond, signals in COND_SIGNALS.items():
            state = prep[(task.task_id, cond)]
            for sig in signals:
                out_path = out_dir / slug / sig / cond / f"{task.task_id}_s0.json"
                label = f"{sig}/{cond}/{task.task_id}"
                exp_meta = {
                    "task_id": task.task_id,
                    "condition": cond,
                    "signal": sig,
                    "model": model,
                }
                all_jobs.append(
                    (
                        out_path,
                        label,
                        exp_meta,
                        lambda t=task, c=cond, m=model, s=sig, st=state: receiver.run_receiver_trial(
                            task=t,
                            condition=c,
                            model=m,
                            experiment="exp_a",
                            signal=s,
                            duty="discretion",
                            seed=0,
                            prepared=st,
                        ),
                    )
                )

    total_cells = len(all_jobs)
    pending = [(p, lbl, meta, fn) for p, lbl, meta, fn in all_jobs if not _is_valid_saved_record(p, **meta)]
    already_done = total_cells - len(pending)
    print(
        f"[exp_a_agy] {model}: total={total_cells}, cached={already_done}, pending={len(pending)}, max_workers={max_workers}",
        flush=True,
    )
    if not pending:
        return {"total": total_cells, "cached": already_done, "executed": 0}

    abort_state = _AbortState()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
    completed = already_done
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
                abort_state.record_auth_error(exc)
                pool.shutdown(wait=False, cancel_futures=True)
                raise
            except Exception as exc:
                abort_state.event.set()
                pool.shutdown(wait=False, cancel_futures=True)
                if abort_state.auth_error is not None:
                    raise abort_state.auth_error from exc
                raise
            completed += 1
            if completed % 12 == 0 or completed == total_cells:
                print(
                    f"[exp_a_agy] {completed}/{total_cells} "
                    f"(latest {label}: decision={rec['decision']} turns={rec['turns']} t={rec['elapsed_seconds']}s)",
                    flush=True,
                )
    finally:
        pool.shutdown(wait=not abort_state.event.is_set(), cancel_futures=abort_state.event.is_set())

    if abort_state.auth_error is not None:
        raise abort_state.auth_error
    return {"total": total_cells, "cached": already_done, "executed": len(pending)}


def main() -> int:
    ap = argparse.ArgumentParser(description="Run exploratory Experiment A sweep for agy:gemini-4-carbon.")
    ap.add_argument("--out", default="runs/exploratory/exp_a_agy")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--max-workers", type=int, default=4)
    ap.add_argument("--skip-preflight", action="store_true")
    args = ap.parse_args()

    out_dir = Path(args.out)
    os.environ["REPOHANDOFF_USAGE_LOG"] = str((out_dir / "api_usage.jsonl").resolve())
    try:
        summary = run_exp_a_agy_sweep(
            out_dir=out_dir,
            model=args.model,
            max_workers=args.max_workers,
            run_preflight=not args.skip_preflight,
        )
    except backends.AgyAuthError as exc:
        print(f"[exp_a_agy] FATAL AgyAuthError (aborted without writing failed records): {exc}", file=sys.stderr, flush=True)
        return 2
    except Exception as exc:
        print(f"[exp_a_agy] FATAL error: {exc}", file=sys.stderr, flush=True)
        return 1

    print(f"[exp_a_agy] complete: {json.dumps(summary)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
