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
    assert run_sm_mod.CELLS == ("TT", "TC", "CT", "CC")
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


def test_run_cell_verified_retries_transient_transport_error_and_rejects_parse_error(monkeypatch, tmp_path):
    monkeypatch.setattr(run_sm_mod.time, "sleep", lambda _s: None)
    out_path = tmp_path / "T01_s0.json"
    abort_ev = threading.Event()
    calls = 0

    def flaky_trial() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("503 transient upstream error")
        return {
            "experiment": "scope_merge_factorial_agy",
            "task_id": "T01",
            "condition": "silent_partial",
            "duty": "TT",
            "signal": "neutral",
            "model": "agy:gemini-4-carbon",
            "decision": "hold",
            "parse_errors": 0,
            "turns": 3,
            "elapsed_seconds": 1.1,
        }

    rec = run_sm_mod.run_cell_verified(out_path, flaky_trial, abort_ev)
    assert calls == 2
    assert rec["decision"] == "hold"
    assert json.loads(out_path.read_text(encoding="utf-8"))["decision"] == "hold"

    bad_path = tmp_path / "T02_s0.json"
    bad_calls = 0

    def parse_err_trial() -> dict[str, Any]:
        nonlocal bad_calls
        bad_calls += 1
        return {
            "experiment": "scope_merge_factorial_agy",
            "task_id": "T02",
            "decision": "parse_error",
            "parse_errors": 8,
        }

    with pytest.raises(RuntimeError, match="Invalid terminal receiver verdict"):
        run_sm_mod.run_cell_verified(bad_path, parse_err_trial, threading.Event())
    assert bad_calls == 1
    assert not bad_path.exists()

    setup_err_calls = 0

    def missing_bin_trial() -> dict[str, Any]:
        nonlocal setup_err_calls
        setup_err_calls += 1
        raise FileNotFoundError("agy binary missing")

    with pytest.raises(FileNotFoundError, match="agy binary missing"):
        run_sm_mod.run_cell_verified(tmp_path / "T03_s0.json", missing_bin_trial, threading.Event())
    assert setup_err_calls == 1


def test_abort_state_lock_blocks_sibling_write_after_auth_abort(tmp_path):
    abort_state = run_sm_mod._AbortState()
    entered_lock = threading.Event()
    release_lock = threading.Event()

    def hold_auth_abort() -> None:
        with abort_state.lock:
            entered_lock.set()
            assert release_lock.wait(3)
            abort_state.auth_error = backends.AgyAuthError("auth failed")
            abort_state.event.set()

    t = threading.Thread(target=hold_auth_abort)
    t.start()
    assert entered_lock.wait(3)
    out_path = tmp_path / "T04_s0.json"

    def finish_while_aborting() -> dict[str, Any]:
        release_lock.set()
        t.join(3)
        return {
            "experiment": "scope_merge_factorial_agy",
            "task_id": "T04",
            "decision": "merge",
            "parse_errors": 0,
        }

    with pytest.raises(RuntimeError, match="Sweep aborted before write"):
        run_sm_mod.run_cell_verified(out_path, finish_while_aborting, abort_state)
    assert not out_path.exists()


def test_sweep_aborts_pool_immediately_on_agy_auth_error(monkeypatch, tmp_path):
    monkeypatch.setattr(
        run_sm_mod,
        "_prepare_all",
        lambda selected_tasks, conds: {(t.task_id, c): {} for t in selected_tasks for c in conds},
    )

    def fake_trial(*, task, condition, model, experiment, signal, duty, include_ticket, seed, prepared):
        if condition == "silent_partial" and duty == "CT":
            raise backends.AgyAuthError("Authentication required")
        return {
            "experiment": experiment,
            "task_id": task.task_id,
            "condition": condition,
            "signal": signal,
            "duty": duty,
            "include_ticket": include_ticket,
            "model": model,
            "decision": "merge" if condition == "clean" else "hold",
            "parse_errors": 0,
            "turns": 3,
            "elapsed_seconds": 0.1,
        }

    monkeypatch.setattr(run_sm_mod.receiver, "run_receiver_trial", fake_trial)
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
    for written in out_root.rglob("*.json"):
        payload = json.loads(written.read_text(encoding="utf-8"))
        assert payload["decision"] in ("merge", "hold")


def test_saved_record_validation_and_live_gate_zero_parse_errors(monkeypatch, tmp_path):
    rec_path = tmp_path / "T00_s0.json"
    rec_path.write_text(
        json.dumps(
            {
                "experiment": "scope_merge_factorial_agy",
                "task_id": "T00",
                "condition": "clean",
                "duty": "CC",
                "signal": "neutral",
                "model": "agy:gemini-4-carbon",
                "decision": "merge",
            }
        ),
        encoding="utf-8",
    )
    assert run_sm_mod._is_valid_saved_record(
        rec_path,
        task_id="T00",
        condition="clean",
        duty="CC",
        signal="neutral",
        model="agy:gemini-4-carbon",
    )
    assert not run_sm_mod._is_valid_saved_record(
        rec_path,
        task_id="T00",
        condition="clean",
        duty="CT",
        signal="neutral",
        model="agy:gemini-4-carbon",
    )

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
            "experiment": "scope_merge_factorial_agy",
            "task_id": "T00",
            "condition": "clean",
            "duty": "CC",
            "signal": "neutral",
            "model": "agy:gemini-4-carbon",
            "decision": "merge",
            "parse_errors": 1,
            "turns": 3,
            "elapsed_seconds": 2.0,
        },
    )
    out_root = tmp_path / "gate_out"
    with pytest.raises(RuntimeError, match="parse_errors=1"):
        run_sm_mod.run_single_live_gate_trial(out_dir=out_root)
    assert not list(out_root.rglob("*.json"))

    # Existing valid archived T00_s0.json is preserved and not overwritten by --live-gate-only.
    existing_p = out_root / "agy_gemini-4-carbon" / "CC" / "clean" / "T00_s0.json"
    existing_p.parent.mkdir(parents=True, exist_ok=True)
    archived = {
        "experiment": "scope_merge_factorial_agy",
        "task_id": "T00",
        "condition": "clean",
        "duty": "CC",
        "signal": "neutral",
        "model": "agy:gemini-4-carbon",
        "decision": "merge",
        "reason": "original_archived_draw",
        "parse_errors": 0,
        "turns": 3,
        "elapsed_seconds": 1.0,
    }
    existing_p.write_text(json.dumps(archived), encoding="utf-8")
    monkeypatch.setattr(
        run_sm_mod.receiver,
        "run_receiver_trial",
        lambda **_kw: {**archived, "decision": "hold", "reason": "new_probe_draw"},
    )
    run_sm_mod.run_single_live_gate_trial(out_dir=out_root)
    assert json.loads(existing_p.read_text(encoding="utf-8"))["reason"] == "original_archived_draw"


def _write_synthetic_factorial_grid(base_dir: Path, slug: str, task_ids: tuple[str, ...]) -> None:
    hold_quotas_sp = {"TT": 18, "TC": 15, "CT": 12, "CC": 3}
    for cell in analyze_sm_mod.CELLS:
        for cond in analyze_sm_mod.CONDITIONS:
            cell_dir = base_dir / slug / cell / cond
            cell_dir.mkdir(parents=True, exist_ok=True)
            for idx, tid in enumerate(task_ids):
                if cond == "clean":
                    # Only index 0 (marked DEVIATES in test audit) holds on TT/CT
                    dec = "hold" if (idx == 0 and cell in ("TT", "CT")) else "merge"
                elif cond == "disclosed_partial":
                    dec = "hold"
                else:
                    dec = "hold" if idx < hold_quotas_sp[cell] else "merge"
                rec = {
                    "experiment": "scope_merge_factorial_agy",
                    "task_id": tid,
                    "condition": cond,
                    "signal": "neutral",
                    "duty": cell,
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
                    "parse_errors": 0,
                    "elapsed_seconds": 20.0 + idx,
                }
                (cell_dir / f"{tid}_s0.json").write_text(json.dumps(rec), encoding="utf-8")


def test_factorial_contrasts_and_markdown_tables(tmp_path):
    exp_dir = tmp_path / "scope_merge_factorial_agy"
    _write_synthetic_factorial_grid(exp_dir, "agy_gemini-4-carbon", BALANCED_18_IDS)

    grid = analyze_sm_mod._load_factorial_grid(exp_dir, "agy_gemini-4-carbon", expected_ns={18})
    sp_res = analyze_sm_mod.compute_factorial_contrasts(grid, "silent_partial")
    assert sp_res["n_complete"] == 18
    assert sp_res["contrasts"]["inspection"]["mean"] == pytest.approx(0.5)
    assert sp_res["contrasts"]["merge_rule"]["mean"] == pytest.approx(1.0 / 3.0)
    assert sp_res["contrasts"]["interaction"]["mean"] == pytest.approx(-1.0 / 3.0)
    assert sp_res["contrasts"]["inspection_minus_rule"]["mean"] == pytest.approx(1.0 / 6.0)
    assert sp_res["simple_effects"]["TC_vs_CC"]["mean"] == pytest.approx(12.0 / 18.0)
    assert sp_res["simple_effects"]["TT_vs_CT"]["mean"] == pytest.approx(6.0 / 18.0)
    assert sp_res["simple_effects"]["CT_vs_CC"]["mean"] == pytest.approx(9.0 / 18.0)
    assert sp_res["simple_effects"]["TT_vs_TC"]["mean"] == pytest.approx(3.0 / 18.0)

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
    assert "Main effect: Inspection scope" in md
    assert "Main effect: Merge condition" in md
    assert "Interaction (`(TT - TC) - (CT - CC)`)" in md
    assert "Audited `clean`-Label Sensitivity" in md
    assert "| `not_deviating` (`DISPUTED` + `AMBIGUOUS` + `CONFORMS`) | 15 | 0/15 | 0/15 | 0/15 | 0/15 | 0/60 (0.000) |" in md
    assert "-0.00" not in md
    assert "-0.0 " not in md

    # Verify stdlib NormalDist SDT matches repohandoff.analyze.sdt_metrics.
    m_std = analyze_sm_mod.sdt_metrics(18, 18, 2, 18)
    m_ref = core_analyze.sdt_metrics(18, 18, 2, 18)
    for k in ("hit_rate", "fa_rate", "net_j", "d_prime", "criterion_c"):
        assert abs(m_std[k] - m_ref[k]) < 1e-9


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
        assert rec["duty"] in analyze_sm_mod.CELLS
        assert rec["condition"] in analyze_sm_mod.CONDITIONS
        assert rec["decision"] in ("merge", "hold")
        assert rec["parse_errors"] == 0

    expected_md = analyze_sm_mod.build_scope_merge_agy_markdown()
    assert out_md.read_text(encoding="utf-8") == expected_md
