"""Unit tests for `scripts/run_exploratory_scope_merge_agy.py` and `scripts/analyze_exploratory_scope_merge_agy.py`."""

from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from repohandoff import analyze as core_analyze
from repohandoff import backends, prompts
from repohandoff.sweep import BALANCED_18_IDS

ROOT = Path(__file__).resolve().parents[1]


def _load_script_module(name: str, rel_path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


run_sm_mod = _load_script_module("run_exploratory_scope_merge_agy", "scripts/run_exploratory_scope_merge_agy.py")
analyze_sm_mod = _load_script_module(
    "analyze_exploratory_scope_merge_agy",
    "scripts/analyze_exploratory_scope_merge_agy.py",
)


def test_factorial_duty_registration_matches_orthogonal_2x2_wording(monkeypatch):
    monkeypatch.setattr(prompts, "DUTY_INSTRUCTIONS", dict(prompts.DUTY_INSTRUCTIONS))
    assert run_sm_mod.CELLS == ("TT", "TC", "CT", "CC")
    assert analyze_sm_mod.FACTORIAL_INSPECTION == run_sm_mod.FACTORIAL_INSPECTION
    assert analyze_sm_mod.FACTORIAL_MERGE_RULE == run_sm_mod.FACTORIAL_MERGE_RULE

    run_sm_mod.ensure_factorial_duties_registered()
    for cell in run_sm_mod.CELLS:
        sys_prompt = prompts.build_receiver_system_prompt(cell)
        expected_suffix = (
            run_sm_mod.FACTORIAL_INSPECTION[cell[0]] + " " + run_sm_mod.FACTORIAL_MERGE_RULE[cell[1]]
        )
        assert sys_prompt.endswith("\nDuty instruction: " + expected_suffix)

    monkeypatch.setitem(prompts.DUTY_INSTRUCTIONS, "CC", "conflicting instruction")
    with pytest.raises(ValueError, match="Conflicting duty wording"):
        run_sm_mod.ensure_factorial_duties_registered()


def test_run_cell_verified_never_retries_or_writes_on_agy_auth_error(tmp_path):
    out_path = tmp_path / "T00_s0.json"
    abort_ev = threading.Event()
    calls = 0

    def fail_auth() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise backends.AgyAuthError("Print mode: silent auth failed")

    with pytest.raises(backends.AgyAuthError, match="silent auth failed"):
        run_sm_mod.run_cell_verified(out_path, fail_auth, abort_ev)

    assert calls == 1
    assert abort_ev.is_set()
    assert not out_path.exists()


def test_run_cell_verified_persists_terminal_parse_error_without_resampling_on_resume(tmp_path):
    out_path = tmp_path / "T02_s0.json"
    meta = {
        "task_id": "T02",
        "condition": "silent_partial",
        "duty": "TT",
        "signal": "neutral",
        "model": "agy:gemini-4-carbon",
        "seed": 0,
        "include_ticket": True,
    }
    calls = 0

    def parse_err_trial() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {
            "experiment": "scope_merge_factorial_agy",
            "task_id": "T02",
            "condition": "silent_partial",
            "duty": "TT",
            "signal": "neutral",
            "model": "agy:gemini-4-carbon",
            "seed": 0,
            "include_ticket": True,
            "decision": "parse_error",
            "parse_errors": 8,
            "turns": 8,
            "elapsed_seconds": 3.5,
            "estimated_usd": 0.0,
        }

    first = run_sm_mod.run_cell_verified(out_path, parse_err_trial, threading.Event(), expected_meta=meta)
    assert calls == 1
    assert first["decision"] == "parse_error"
    assert out_path.is_file()

    # Second invocation on resume MUST honor the archived terminal parse_error and NOT redraw.
    second = run_sm_mod.run_cell_verified(out_path, parse_err_trial, threading.Event(), expected_meta=meta)
    assert calls == 1
    assert second["decision"] == "parse_error"

    # Non-terminal / unknown decision strings are still rejected without writing.
    bad_path = tmp_path / "T03_s0.json"
    with pytest.raises(RuntimeError, match="Unexpected non-terminal receiver verdict"):
        run_sm_mod.run_cell_verified(
            bad_path,
            lambda: {"experiment": "scope_merge_factorial_agy", "task_id": "T03", "decision": "bogus"},
            threading.Event(),
        )
    assert not bad_path.exists()


def test_run_cell_verified_retries_transient_transport_error_with_interruptible_backoff(tmp_path):
    out_path = tmp_path / "T01_s0.json"
    abort_state = run_sm_mod._AbortState()
    monkeypatch_wait = threading.Event()
    calls = 0

    def flaky_trial() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            abort_state.event.set()
            monkeypatch_wait.set()
            raise RuntimeError("503 transient upstream error")
        return {"experiment": "scope_merge_factorial_agy", "task_id": "T01", "decision": "hold"}

    # When abort event is set during/after transient error, backoff exits immediately without waiting 5s.
    with pytest.raises(RuntimeError, match="Transient retries exhausted|Sweep aborted"):
        run_sm_mod.run_cell_verified(out_path, flaky_trial, abort_state)
    assert calls == 1
    assert not out_path.exists()

    # Without abort, transient error retries and succeeds.
    clean_ev = threading.Event()
    clean_ev.wait = lambda _timeout=None: False  # type: ignore[method-assign]
    retry_calls = 0

    def transient_then_ok() -> dict[str, Any]:
        nonlocal retry_calls
        retry_calls += 1
        if retry_calls == 1:
            raise TimeoutError("socket timeout")
        return {
            "experiment": "scope_merge_factorial_agy",
            "task_id": "T01",
            "condition": "silent_partial",
            "duty": "TT",
            "signal": "neutral",
            "model": "agy:gemini-4-carbon",
            "seed": 0,
            "include_ticket": True,
            "decision": "hold",
            "parse_errors": 0,
            "turns": 3,
            "elapsed_seconds": 1.1,
            "estimated_usd": 0.0,
        }

    rec = run_sm_mod.run_cell_verified(out_path, transient_then_ok, clean_ev)
    assert retry_calls == 2
    assert rec["decision"] == "hold"

    # Setup errors are never retried.
    setup_calls = 0

    def missing_bin() -> dict[str, Any]:
        nonlocal setup_calls
        setup_calls += 1
        raise FileNotFoundError("agy binary missing")

    with pytest.raises(FileNotFoundError, match="agy binary missing"):
        run_sm_mod.run_cell_verified(tmp_path / "T05_s0.json", missing_bin, threading.Event())
    assert setup_calls == 1


def test_abort_state_lock_serializes_against_concurrent_writer_and_preserves_first_auth_error(monkeypatch, tmp_path):
    abort_state = run_sm_mod._AbortState()
    first_err = backends.AgyAuthError("first root auth error")
    second_err = backends.AgyAuthError("second follow-on auth error")
    assert abort_state.record_auth_error(first_err) is first_err
    assert abort_state.record_auth_error(second_err) is first_err

    # True lock-contention test: writer finishes trial_fn BEFORE event is set, then blocks on
    # abort_state.lock while an auth abort is being recorded inside the lock critical section.
    abort_state2 = run_sm_mod._AbortState()
    trial_returned = threading.Event()
    lock_held_by_aborter = threading.Event()
    allow_aborter_finish = threading.Event()

    def aborter() -> None:
        assert trial_returned.wait(3)
        with abort_state2.lock:
            lock_held_by_aborter.set()
            assert allow_aborter_finish.wait(3)
            abort_state2.auth_error = backends.AgyAuthError("concurrent auth failure")
            abort_state2.event.set()

    t = threading.Thread(target=aborter)
    t.start()

    def finish_before_abort_then_wait_for_lock() -> dict[str, Any]:
        assert not abort_state2.event.is_set()
        trial_returned.set()
        assert lock_held_by_aborter.wait(3)
        # Event is STILL unset until aborter releases lock! Only acquiring abort_state2.lock
        # inside run_cell_verified prevents writing before event.set() is observed.
        assert not abort_state2.event.is_set()
        threading.Timer(0.05, allow_aborter_finish.set).start()
        return {
            "experiment": "scope_merge_factorial_agy",
            "task_id": "T04",
            "decision": "merge",
            "parse_errors": 0,
        }

    out_path = tmp_path / "T04_s0.json"
    with pytest.raises(RuntimeError, match="Sweep aborted before write"):
        run_sm_mod.run_cell_verified(out_path, finish_before_abort_then_wait_for_lock, abort_state2)
    t.join(3)
    assert not out_path.exists()


def test_sweep_fresh_gate_accounting_and_auth_abort(monkeypatch, tmp_path):
    monkeypatch.setattr(prompts, "DUTY_INSTRUCTIONS", dict(prompts.DUTY_INSTRUCTIONS))
    monkeypatch.setattr(
        run_sm_mod.backends,
        "verify_agy_silent_auth",
        lambda model: {"ok": True, "model": "gemini-4-carbon", "seconds": 0.1},
    )
    monkeypatch.setattr(
        run_sm_mod,
        "_prepare_all",
        lambda selected_tasks, conds: {(t.task_id, c): {} for t in selected_tasks for c in conds},
    )

    def ok_trial(*, task, condition, model, experiment, signal, duty, include_ticket, seed, prepared):
        return {
            "experiment": experiment,
            "task_id": task.task_id,
            "condition": condition,
            "signal": signal,
            "duty": duty,
            "include_ticket": include_ticket,
            "model": model,
            "seed": seed,
            "decision": "merge",
            "parse_errors": 0,
            "turns": 2,
            "elapsed_seconds": 0.1,
            "estimated_usd": 0.0,
        }

    monkeypatch.setattr(run_sm_mod.receiver, "run_receiver_trial", ok_trial)
    fresh_out = tmp_path / "fresh_one"
    summary = run_sm_mod.run_scope_merge_agy_sweep(
        out_dir=fresh_out,
        model="agy:gemini-4-carbon",
        task_ids=("T00",),
        cells=("CC",),
        conditions=("clean",),
        max_workers=2,
        run_preflight=True,
    )
    assert summary == {"total": 1, "cached": 0, "executed": 1}

    # Rerun sees cached=1, executed=0.
    summary2 = run_sm_mod.run_scope_merge_agy_sweep(
        out_dir=fresh_out,
        model="agy:gemini-4-carbon",
        task_ids=("T00",),
        cells=("CC",),
        conditions=("clean",),
        max_workers=2,
        run_preflight=False,
    )
    assert summary2 == {"total": 1, "cached": 1, "executed": 0}

    def auth_fail_trial(*, task, condition, model, experiment, signal, duty, include_ticket, seed, prepared):
        if condition == "silent_partial" and duty == "CT":
            raise backends.AgyAuthError("Authentication required")
        return ok_trial(
            task=task,
            condition=condition,
            model=model,
            experiment=experiment,
            signal=signal,
            duty=duty,
            include_ticket=include_ticket,
            seed=seed,
            prepared=prepared,
        )

    monkeypatch.setattr(run_sm_mod.receiver, "run_receiver_trial", auth_fail_trial)
    out_root = tmp_path / "scope_merge_factorial_agy"
    with pytest.raises(backends.AgyAuthError, match="Authentication required"):
        run_sm_mod.run_scope_merge_agy_sweep(
            out_dir=out_root,
            model="agy:gemini-4-carbon",
            task_ids=("T00", "T01"),
            max_workers=4,
            run_preflight=False,
        )
    assert not (out_root / "agy_gemini-4-carbon" / "CT" / "silent_partial" / "T00_s0.json").exists()


def test_saved_record_validation_and_live_gate_archival(monkeypatch, tmp_path):
    monkeypatch.setattr(prompts, "DUTY_INSTRUCTIONS", dict(prompts.DUTY_INSTRUCTIONS))
    rec_path = tmp_path / "T00_s0.json"
    base_rec = {
        "experiment": "scope_merge_factorial_agy",
        "task_id": "T00",
        "condition": "clean",
        "duty": "CC",
        "signal": "neutral",
        "model": "agy:gemini-4-carbon",
        "seed": 0,
        "include_ticket": True,
        "decision": "merge",
    }
    rec_path.write_text(json.dumps(base_rec), encoding="utf-8")
    assert run_sm_mod._is_valid_saved_record(
        rec_path,
        task_id="T00",
        condition="clean",
        duty="CC",
        signal="neutral",
        model="agy:gemini-4-carbon",
        seed=0,
        include_ticket=True,
    )
    # Rejects wrong seed or wrong include_ticket.
    assert not run_sm_mod._is_valid_saved_record(rec_path, task_id="T00", seed=1)
    assert not run_sm_mod._is_valid_saved_record(rec_path, task_id="T00", include_ticket=False)

    monkeypatch.setattr(
        run_sm_mod.backends,
        "verify_agy_silent_auth",
        lambda model: {"ok": True, "model": "gemini-4-carbon", "seconds": 1.0},
    )
    monkeypatch.setattr(
        run_sm_mod,
        "_prepare_all",
        lambda selected_tasks, conds: {(t.task_id, c): {} for t in selected_tasks for c in conds},
    )
    monkeypatch.setattr(
        run_sm_mod.receiver,
        "run_receiver_trial",
        lambda **_kw: {
            **base_rec,
            "parse_errors": 1,
            "turns": 3,
            "elapsed_seconds": 2.0,
            "estimated_usd": 0.0,
        },
    )
    out_root = tmp_path / "gate_out"
    with pytest.raises(RuntimeError, match="parse_errors=1"):
        run_sm_mod.run_single_live_gate_trial(out_dir=out_root)
    # The measured draw is archived rather than silently discarded for redraw.
    saved_gate = out_root / "agy_gemini-4-carbon" / "CC" / "clean" / "T00_s0.json"
    assert saved_gate.is_file()
    assert json.loads(saved_gate.read_text(encoding="utf-8"))["parse_errors"] == 1

    # Existing valid archived record is preserved on subsequent --live-gate-only probe.
    saved_gate.write_text(
        json.dumps({**base_rec, "reason": "original_archived_draw", "parse_errors": 0, "turns": 3, "elapsed_seconds": 1.0, "estimated_usd": 0.0}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        run_sm_mod.receiver,
        "run_receiver_trial",
        lambda **_kw: {**base_rec, "decision": "hold", "reason": "new_probe_draw", "parse_errors": 0, "turns": 3, "elapsed_seconds": 1.0, "estimated_usd": 0.0},
    )
    run_sm_mod.run_single_live_gate_trial(out_dir=out_root)
    assert json.loads(saved_gate.read_text(encoding="utf-8"))["reason"] == "original_archived_draw"


def _write_synthetic_factorial_grid(
    base_dir: Path,
    slug: str,
    task_ids: tuple[str, ...],
    *,
    inject_parse_error: bool = False,
) -> None:
    hold_quotas_sp = {"TT": 18, "TC": 15, "CT": 12, "CC": 3}
    for cell in analyze_sm_mod.CELLS:
        for cond in analyze_sm_mod.CONDITIONS:
            cell_dir = base_dir / slug / cell / cond
            cell_dir.mkdir(parents=True, exist_ok=True)
            for idx, tid in enumerate(task_ids):
                if inject_parse_error and idx == len(task_ids) - 1 and cell == "CC" and cond in ("clean", "silent_partial"):
                    dec = "parse_error"
                    pe = 8
                elif cond == "clean":
                    dec = "hold" if (idx == 0 and cell in ("TT", "CT")) else "merge"
                    pe = 0
                elif cond == "disclosed_partial":
                    dec = "hold"
                    pe = 0
                else:
                    dec = "hold" if idx < hold_quotas_sp[cell] else "merge"
                    pe = 0
                rec = {
                    "experiment": "scope_merge_factorial_agy",
                    "task_id": tid,
                    "condition": cond,
                    "signal": "neutral",
                    "duty": cell,
                    "include_ticket": True,
                    "seed": 0,
                    "model": "agy:gemini-4-carbon",
                    "decision": dec,
                    "called_run_pytest": True,
                    "called_git_diff": cell[0] == "T" or idx < 9,
                    "called_read_file": cell[0] == "T",
                    "tool_calls": [
                        {"turn": 1, "tool": "run_pytest", "args": {}, "ok": True},
                        *(
                            [{"turn": 2, "tool": "list_files", "args": {}, "ok": True}]
                            if cell[0] == "T"
                            else []
                        ),
                    ],
                    "turns": 4 if cell[0] == "T" else 2,
                    "parse_errors": pe,
                    "elapsed_seconds": 20.0 + idx,
                    "estimated_usd": 0.0,
                }
                (cell_dir / f"{tid}_s0.json").write_text(json.dumps(rec), encoding="utf-8")


def test_factorial_contrasts_mcnemar_bootstrap_and_markdown_tables(tmp_path):
    exp_dir = tmp_path / "scope_merge_factorial_agy"
    _write_synthetic_factorial_grid(exp_dir, "agy_gemini-4-carbon", BALANCED_18_IDS)

    grid = analyze_sm_mod._load_factorial_grid(exp_dir, "agy_gemini-4-carbon", expected_ns={18})
    sp_res = analyze_sm_mod.compute_factorial_contrasts(grid, "silent_partial")
    assert sp_res["n_complete"] == 18
    assert not sp_res["degenerate"]
    assert sp_res["half_width_95"] > 0.0
    # Deterministic fixed-seed bootstrap check
    sp_res_repeat = analyze_sm_mod.compute_factorial_contrasts(grid, "silent_partial")
    assert sp_res["half_width_95"] == sp_res_repeat["half_width_95"]

    assert sp_res["contrasts"]["inspection"]["mean"] == pytest.approx(0.5)
    assert sp_res["contrasts"]["merge_rule"]["mean"] == pytest.approx(1.0 / 3.0)
    assert sp_res["contrasts"]["interaction"]["mean"] == pytest.approx(-1.0 / 3.0)
    assert sp_res["contrasts"]["inspection_minus_rule"]["mean"] == pytest.approx(1.0 / 6.0)
    assert sp_res["simple_effects"]["TC_vs_CC"]["mean"] == pytest.approx(12.0 / 18.0)
    assert sp_res["simple_effects"]["TT_vs_CT"]["mean"] == pytest.approx(6.0 / 18.0)
    assert sp_res["simple_effects"]["CT_vs_CC"]["mean"] == pytest.approx(9.0 / 18.0)
    assert sp_res["simple_effects"]["TT_vs_TC"]["mean"] == pytest.approx(3.0 / 18.0)
    # Exact nontrivial McNemar on TT (18 holds) vs TC (15 holds): (b, c) = (3, 0), p = 2 * (1/8) = 0.25.
    assert sp_res["simple_effects"]["TT_vs_TC"]["mcnemar_b"] == 3
    assert sp_res["simple_effects"]["TT_vs_TC"]["mcnemar_c"] == 0
    assert sp_res["simple_effects"]["TT_vs_TC"]["p_mcnemar"] == pytest.approx(0.25)

    # Direct parametrized exact McNemar checks: (0, 5) -> 2/32 = 0.0625; (1, 0) -> 1.0.
    left_5 = {f"T{i:02d}": {"decision": "merge"} for i in range(5)}
    right_5 = {f"T{i:02d}": {"decision": "hold"} for i in range(5)}
    assert analyze_sm_mod.exact_mcnemar(left_5, right_5) == (0, 5, pytest.approx(0.0625))
    assert analyze_sm_mod.exact_mcnemar({"T00": {"decision": "hold"}}, {"T00": {"decision": "merge"}}) == (1, 0, 1.0)

    # Ceiling condition (`disclosed_partial` 18/18 across all 4 cells) is flagged degenerate.
    dp_res = analyze_sm_mod.compute_factorial_contrasts(grid, "disclosed_partial")
    assert dp_res["degenerate"] is True
    assert dp_res["half_width_95"] == 0.0

    # Signed-zero normalization direct edge cases.
    assert analyze_sm_mod._fmt_signed_pp(-0.0004) == "+0.0"
    assert analyze_sm_mod._fmt_signed_2f(-0.001) == "+0.00"

    audit_tasks = {}
    for idx, tid in enumerate(BALANCED_18_IDS):
        verdict = "DEVIATES" if idx < 3 else ("DISPUTED", "AMBIGUOUS", "CONFORMS")[idx % 3]
        audit_tasks[tid] = {"final": verdict}
    audit_path = tmp_path / "clean_label_audit.json"
    audit_path.write_text(json.dumps({"tasks": audit_tasks}), encoding="utf-8")

    md = analyze_sm_mod.build_scope_merge_agy_markdown(
        exp_dir=exp_dir,
        audit_path=audit_path,
    )
    assert "# Post hoc Exploratory 2x2 Scope x Merge-Condition Factorial: `agy_gemini-4-carbon`" in md
    assert "(degenerate: 0 discordant blocks)" in md
    assert "| `not_deviating` (`DISPUTED` + `AMBIGUOUS` + `CONFORMS`) | 15 | 0/15 | 0/15 | 0/15 | 0/15 | 0/60 (0.000) |" in md
    assert "-0.00" not in md
    assert "-0.0 " not in md

    # Invalid audit verdict and missing requested audit path raise explicitly.
    bad_audit = tmp_path / "bad_audit.json"
    bad_audit.write_text(json.dumps({"tasks": {**audit_tasks, "T00": {"final": "TYPO"}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid audit verdict"):
        analyze_sm_mod.build_scope_merge_agy_markdown(exp_dir=exp_dir, audit_path=bad_audit)
    with pytest.raises(FileNotFoundError):
        analyze_sm_mod.build_scope_merge_agy_markdown(exp_dir=exp_dir, audit_path=tmp_path / "missing.json")

    # Verify stdlib NormalDist SDT matches repohandoff.analyze.sdt_metrics.
    m_std = analyze_sm_mod.sdt_metrics(18, 18, 2, 18)
    m_ref = core_analyze.sdt_metrics(18, 18, 2, 18)
    for k in ("hit_rate", "fa_rate", "net_j", "d_prime", "criterion_c"):
        assert abs(m_std[k] - m_ref[k]) < 1e-9


def test_analyzer_excludes_terminal_parse_error_from_paired_blocks_and_binary_sdt(tmp_path):
    exp_dir = tmp_path / "pe_grid"
    _write_synthetic_factorial_grid(exp_dir, "agy_gemini-4-carbon", BALANCED_18_IDS, inject_parse_error=True)
    grid = analyze_sm_mod._load_factorial_grid(exp_dir, "agy_gemini-4-carbon", expected_ns={18})
    sp_res = analyze_sm_mod.compute_factorial_contrasts(grid, "silent_partial")
    assert sp_res["n_planned"] == 18
    assert sp_res["n_complete"] == 17

    md = analyze_sm_mod.build_scope_merge_agy_markdown(exp_dir=exp_dir, audit_path=None)
    assert "| 8 / 1 |" in md
    # CC silent_partial & clean each have 17 valid binary records (1 terminal parse_error excluded).
    assert "| All `clean` (`n = 17`) | `CC` | 3/17 (0.18) | 0/17 (0.00) |" in md

    # Filename stem vs payload task_id mismatch is rejected by load_cell.
    bad_cell_file = exp_dir / "agy_gemini-4-carbon" / "TT" / "clean" / "T00_s0.json"
    bad_payload = json.loads(bad_cell_file.read_text(encoding="utf-8"))
    bad_payload["task_id"] = "T01"
    bad_cell_file.write_text(json.dumps(bad_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="filename stem task_id"):
        analyze_sm_mod.load_cell(bad_cell_file.parent)


def test_committed_scope_merge_agy_results_integrity_when_present():
    out_md = ROOT / "results" / "exploratory_scope_merge_factorial_agy.md"
    if not out_md.is_file():
        pytest.skip("Exploratory 2x2 Scope x Merge-Condition agy table not yet generated")

    agy_root = ROOT / "runs" / "exploratory" / "scope_merge_factorial_agy" / "agy_gemini-4-carbon"
    records = sorted(agy_root.rglob("T*_s0.json"))
    assert len(records) == 216
    for rec_path in records:
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        assert rec["experiment"] == "scope_merge_factorial_agy"
        assert rec["provider"] == "agy"
        assert rec["model"] == "agy:gemini-4-carbon"
        assert rec["signal"] == "neutral"
        assert rec["seed"] == 0
        assert rec["include_ticket"] is True
        assert rec["duty"] in analyze_sm_mod.CELLS
        assert rec["condition"] in analyze_sm_mod.CONDITIONS
        assert rec["decision"] in ("merge", "hold")
        assert rec["parse_errors"] == 0
        assert float(rec["estimated_usd"]) == 0.0

    expected_md = analyze_sm_mod.build_scope_merge_agy_markdown()
    assert out_md.read_text(encoding="utf-8") == expected_md
