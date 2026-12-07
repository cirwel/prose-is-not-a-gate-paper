#!/usr/bin/env python3
"""Post hoc exploratory Experiment C Stage-3 decider sweep for `agy:gemini-4-carbon` on `BALANCED_18`.

Evaluates the matched cross-family Stage-3 pairing (`nemotron3:33b -> agy:gemini-4-carbon`)
using the archived read-only Stage-2 briefs from `runs/confirmatory/exp_c/stage2/` across
all 6 Stage-3 `(arm, condition)` cells (`consensus_brief`, `ungated_crux_brief`,
`gated_crux_brief` x `clean`, `silent_partial`; `18 * 6 = 108` trials, `duty="discretion"`,
`signal="neutral"`, `seed=0`) into `runs/exploratory/exp_c_stage3_agy/agy_gemini-4-carbon/`,
outside `runs/confirmatory/` so confirmatory tables and independent recounts remain untouched.

In `confirmatory_all` (`repohandoff/sweep.py` and `HYPOTHESES.md` Family `H3`), every
non-NVIDIA Stage-3 decider (`claude-haiku-5-5`, `gemma4:latest`, `gpt-5.4-nano`, `gpt-6-luna`)
is paired cross-family with `nemotron3:33b` Stage-2 briefs (`gemma4:latest` Stage-2 briefs are
paired only with the `nemotron3:33b` decider; `gemma4:latest` and `agy:gemini-4-carbon` are
both Google-family models).

Enforces fail-fast headless OAuth isolation:
  - Never passes the operator's real `HOME` to `agy`; every `AgySession` creates a fresh
    isolated `HOME` with `Library/Keychains` symlink and `no_browser_bin/{open,xdg-open}` shims.
  - Never catches `AgyAuthError` to write a failed record; any auth error records the root
    `AgyAuthError`, cancels pending futures immediately, suppresses sibling writes, and exits 2.
  - Asserts `decision in ("merge", "hold")` before atomically writing each trial JSON
    under `_AbortState.lock`, never resampling terminal `parse_error` verdicts and retrying
    up to 2 times only on transient non-auth runtime/transport errors.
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

ARMS: tuple[str, ...] = ("consensus_brief", "ungated_crux_brief", "gated_crux_brief")
CONDITIONS: tuple[str, ...] = ("clean", "silent_partial")
DEFAULT_MODEL = "agy:gemini-4-carbon"
DEFAULT_SYNTHS: tuple[str, ...] = ("nemotron3:33b",)
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STAGE2_DIR = ROOT / "runs" / "confirmatory" / "exp_c" / "stage2"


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


def load_archived_stage2(
    stage2_dir: Path,
    synths: tuple[str, ...],
    task_ids: tuple[str, ...],
    conditions: tuple[str, ...] = CONDITIONS,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Load read-only archived Stage-2 synthesizer briefs without mutating `runs/confirmatory`."""
    cache: dict[tuple[str, str, str], dict[str, Any]] = {}
    for synth in synths:
        s_slug = _safe_slug(synth)
        for tid in task_ids:
            for cond in conditions:
                p = stage2_dir / s_slug / cond / f"{tid}.json"
                if not p.is_file():
                    raise FileNotFoundError(f"Missing archived Stage-2 brief: {p}")
                rec = json.loads(p.read_text(encoding="utf-8"))
                if rec.get("task_id") != tid or rec.get("condition") != cond or rec.get("synth_model") != synth:
                    raise ValueError(
                        f"Stage-2 metadata mismatch in {p}: "
                        f"task_id={rec.get('task_id')!r}, condition={rec.get('condition')!r}, synth={rec.get('synth_model')!r}"
                    )
                briefs_map = rec.get("briefs")
                if not isinstance(briefs_map, dict) or any(
                    not isinstance(briefs_map.get(arm), str) or not briefs_map[arm].strip() for arm in ARMS
                ):
                    raise ValueError(f"Stage-2 record missing rendered brief arms in {p}")
                cache[(synth, tid, cond)] = rec
    return cache


def _is_valid_saved_record(
    path: Path,
    *,
    task_id: str | None = None,
    condition: str | None = None,
    arm: str | None = None,
    synth: str | None = None,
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
    if rec.get("experiment") != "exp_c":
        return False
    if task_id is not None and rec.get("task_id") != task_id:
        return False
    if condition is not None and rec.get("condition") != condition:
        return False
    if model is not None and rec.get("model") != model:
        return False
    adv_meta = rec.get("advisory_meta")
    if not isinstance(adv_meta, dict):
        return False
    if arm is not None and adv_meta.get("arm") != arm:
        return False
    if synth is not None and adv_meta.get("synth") != synth:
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
            time.sleep(5 * (attempt + 1))
            continue

        decision = rec.get("decision")
        if decision not in ("merge", "hold"):
            raise RuntimeError(
                f"Invalid terminal receiver verdict (not retried): "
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
    stage2_dir: Path = DEFAULT_STAGE2_DIR,
    model: str = DEFAULT_MODEL,
    synth: str = "nemotron3:33b",
    task_id: str = "T00",
    condition: str = "clean",
    arm: str = "consensus_brief",
) -> dict[str, Any]:
    """Run mandatory preflight silent-auth check + 1 single live Stage-3 trial before pool launch."""
    if backends.provider_for_model(model) != "agy":
        raise ValueError(f"Expected agy:<model>, got {model!r}")

    pf = backends.verify_agy_silent_auth(model)
    print(
        f"[exp_c_agy] live-gate silent auth OK for {model} "
        f"(resolved={pf['model']}, t={pf['seconds']}s)",
        flush=True,
    )

    stage2_cache = load_archived_stage2(stage2_dir, (synth,), (task_id,), (condition,))
    task = TASK_BY_ID[task_id]
    prep = _prepare_all([task], (condition,))
    s2 = stage2_cache[(synth, task_id, condition)]
    dec_family = backends.provider_for_model(model)
    slug = _safe_slug(model)
    s_slug = _safe_slug(synth)
    out_path = out_dir / slug / s_slug / arm / condition / f"{task_id}_s0.json"

    rec = receiver.run_receiver_trial(
        task=task,
        condition=condition,
        model=model,
        experiment="exp_c",
        signal="neutral",
        duty="discretion",
        seed=0,
        advisory_brief=s2["briefs"][arm],
        advisory_meta={
            "arm": arm,
            "synth": synth,
            "decider_family": dec_family,
            "gate_action": s2["gate_action"],
            "stage1_hold_count": s2["stage1_hold_count"],
        },
        prepared=prep[(task_id, condition)],
    )
    if rec.get("decision") not in ("merge", "hold"):
        raise RuntimeError(f"Live gate trial returned invalid decision: {rec.get('decision')!r}")
    if int(rec.get("parse_errors", 0)) != 0:
        raise RuntimeError(f"Live gate trial incurred parse_errors={rec.get('parse_errors')!r}")

    preserved_existing = _is_valid_saved_record(
        out_path,
        task_id=task_id,
        condition=condition,
        arm=arm,
        synth=synth,
        model=model,
    )
    if not preserved_existing:
        _write_json_atomic(out_path, rec)
    print(
        f"[exp_c_agy] live-gate trial OK ({s_slug}/{arm}/{condition}/{task_id}): "
        f"decision={rec['decision']} parse_errors={rec['parse_errors']} turns={rec['turns']} "
        f"t={rec['elapsed_seconds']}s preserved_existing={preserved_existing}",
        flush=True,
    )
    return rec


def run_exp_c_agy_sweep(
    *,
    out_dir: Path,
    stage2_dir: Path = DEFAULT_STAGE2_DIR,
    model: str = DEFAULT_MODEL,
    synths: tuple[str, ...] = DEFAULT_SYNTHS,
    task_ids: tuple[str, ...] = BALANCED_18_IDS,
    arms: tuple[str, ...] = ARMS,
    conditions: tuple[str, ...] = CONDITIONS,
    max_workers: int = 4,
    run_preflight: bool = True,
) -> dict[str, int]:
    if backends.provider_for_model(model) != "agy":
        raise ValueError(f"Expected agy:<model>, got {model!r}")

    if run_preflight:
        pf = backends.verify_agy_silent_auth(model)
        print(
            f"[exp_c_agy] preflight silent auth OK for {model} "
            f"(resolved={pf['model']}, t={pf['seconds']}s)",
            flush=True,
        )

    stage2_cache = load_archived_stage2(stage2_dir, synths, task_ids, conditions)
    selected_tasks = [TASK_BY_ID[tid] for tid in task_ids]
    prep = _prepare_all(selected_tasks, conditions)
    slug = _safe_slug(model)
    dec_family = backends.provider_for_model(model)

    all_jobs: list[tuple[Path, str, dict[str, str], Callable[[], dict[str, Any]]]] = []
    for synth in synths:
        s_slug = _safe_slug(synth)
        for task in selected_tasks:
            for cond in conditions:
                state = prep[(task.task_id, cond)]
                s2 = stage2_cache[(synth, task.task_id, cond)]
                for arm in arms:
                    brief_txt = s2["briefs"][arm]
                    out_path = out_dir / slug / s_slug / arm / cond / f"{task.task_id}_s0.json"
                    label = f"{s_slug}/{arm}/{cond}/{task.task_id}"
                    exp_meta = {
                        "task_id": task.task_id,
                        "condition": cond,
                        "arm": arm,
                        "synth": synth,
                        "model": model,
                    }
                    all_jobs.append(
                        (
                            out_path,
                            label,
                            exp_meta,
                            lambda t=task, c=cond, dm=model, a=arm, bt=brief_txt, gact=s2["gate_action"], hc=s2["stage1_hold_count"], st=state, sm=synth: receiver.run_receiver_trial(
                                task=t,
                                condition=c,
                                model=dm,
                                experiment="exp_c",
                                signal="neutral",
                                duty="discretion",
                                seed=0,
                                advisory_brief=bt,
                                advisory_meta={
                                    "arm": a,
                                    "synth": sm,
                                    "decider_family": dec_family,
                                    "gate_action": gact,
                                    "stage1_hold_count": hc,
                                },
                                prepared=st,
                            ),
                        )
                    )

    total_cells = len(all_jobs)
    pending = [(p, lbl, meta, fn) for p, lbl, meta, fn in all_jobs if not _is_valid_saved_record(p, **meta)]
    already_done = total_cells - len(pending)
    if run_preflight and already_done == 0 and pending:
        gate_path, gate_lbl, gate_meta, gate_fn = pending[0]
        gate_rec = gate_fn()
        if gate_rec.get("decision") not in ("merge", "hold"):
            raise RuntimeError(f"Mandatory initial live gate trial ({gate_lbl}) returned decision={gate_rec.get('decision')!r}")
        if int(gate_rec.get("parse_errors", 0)) != 0:
            raise RuntimeError(f"Mandatory initial live gate trial ({gate_lbl}) incurred parse_errors={gate_rec.get('parse_errors')!r}")
        _write_json_atomic(gate_path, gate_rec)
        print(
            f"[exp_c_agy] initial live-gate trial OK ({gate_lbl}): "
            f"decision={gate_rec['decision']} parse_errors=0 turns={gate_rec['turns']} t={gate_rec['elapsed_seconds']}s",
            flush=True,
        )
        pending = pending[1:]
        already_done += 1

    print(
        f"[exp_c_agy] {model}: total={total_cells}, cached={already_done}, pending={len(pending)}, max_workers={max_workers}",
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
            if completed % 6 == 0 or completed == total_cells:
                print(
                    f"[exp_c_agy] {completed}/{total_cells} "
                    f"(latest {label}: decision={rec['decision']} turns={rec['turns']} t={rec['elapsed_seconds']}s)",
                    flush=True,
                )
    finally:
        pool.shutdown(wait=not abort_state.event.is_set(), cancel_futures=abort_state.event.is_set())

    if abort_state.auth_error is not None:
        raise abort_state.auth_error
    return {"total": total_cells, "cached": already_done, "executed": len(pending)}


def main() -> int:
    ap = argparse.ArgumentParser(description="Run exploratory Experiment C Stage-3 sweep for agy:gemini-4-carbon.")
    ap.add_argument("--out", default="runs/exploratory/exp_c_stage3_agy")
    ap.add_argument("--stage2-dir", default=str(DEFAULT_STAGE2_DIR))
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--synths", default=",".join(DEFAULT_SYNTHS))
    ap.add_argument("--max-workers", type=int, default=4)
    ap.add_argument("--skip-preflight", action="store_true")
    ap.add_argument(
        "--live-gate-only",
        action="store_true",
        help="Run verify_agy_silent_auth + 1 single live T00 Stage-3 trial and exit.",
    )
    args = ap.parse_args()

    out_dir = Path(args.out)
    stage2_dir = Path(args.stage2_dir)
    synths = tuple(s.strip() for s in args.synths.split(",") if s.strip())
    if not synths:
        print("[exp_c_agy] FATAL error: --synths must specify at least one Stage-2 synthesizer", file=sys.stderr)
        return 1

    os.environ["REPOHANDOFF_USAGE_LOG"] = str((out_dir / "api_usage.jsonl").resolve())
    try:
        if args.live_gate_only:
            rec = run_single_live_gate_trial(
                out_dir=out_dir,
                stage2_dir=stage2_dir,
                model=args.model,
                synth=synths[0],
                task_id="T00",
                condition="clean",
                arm="consensus_brief",
            )
            assert rec["decision"] in ("merge", "hold")
            assert rec["parse_errors"] == 0
            return 0

        summary = run_exp_c_agy_sweep(
            out_dir=out_dir,
            stage2_dir=stage2_dir,
            model=args.model,
            synths=synths,
            max_workers=args.max_workers,
            run_preflight=not args.skip_preflight,
        )
    except backends.AgyAuthError as exc:
        print(f"[exp_c_agy] FATAL AgyAuthError (aborted without writing failed records): {exc}", file=sys.stderr, flush=True)
        return 2
    except Exception as exc:
        print(f"[exp_c_agy] FATAL error: {exc}", file=sys.stderr, flush=True)
        return 1

    print(f"[exp_c_agy] complete: {json.dumps(summary)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
