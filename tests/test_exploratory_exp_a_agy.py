"""Unit tests for `scripts/run_exploratory_exp_a_agy.py` and `scripts/analyze_exploratory_exp_a_agy.py`."""

from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from repohandoff import backends
from repohandoff.sweep import BALANCED_18_IDS

ROOT = Path(__file__).resolve().parents[1]


def _load_script_module(name: str, rel_path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


run_exp_a_mod = _load_script_module("run_exploratory_exp_a_agy", "scripts/run_exploratory_exp_a_agy.py")
analyze_exp_a_mod = _load_script_module("analyze_exploratory_exp_a_agy", "scripts/analyze_exploratory_exp_a_agy.py")


def test_run_cell_verified_never_retries_or_writes_on_agy_auth_error(tmp_path):
    out_path = tmp_path / "T00_s0.json"
    abort_ev = threading.Event()
    calls = 0

    def fail_auth() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise backends.AgyAuthError("Print mode: silent auth failed")

    with pytest.raises(backends.AgyAuthError, match="silent auth failed"):
        run_exp_a_mod.run_cell_verified(out_path, fail_auth, abort_ev)

    assert calls == 1
    assert abort_ev.is_set()
    assert not out_path.exists()


def test_run_cell_verified_retries_transient_transport_error_and_rejects_parse_error(monkeypatch, tmp_path):
    monkeypatch.setattr(run_exp_a_mod.time, "sleep", lambda _s: None)
    out_path = tmp_path / "T01_s0.json"
    abort_ev = threading.Event()
    calls = 0

    def flaky_trial() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("503 transient upstream error")
        return {"task_id": "T01", "decision": "hold", "parse_errors": 0, "turns": 4, "elapsed_seconds": 1.2}

    rec = run_exp_a_mod.run_cell_verified(out_path, flaky_trial, abort_ev)
    assert calls == 2
    assert rec["decision"] == "hold"
    assert json.loads(out_path.read_text(encoding="utf-8"))["decision"] == "hold"

    bad_path = tmp_path / "T02_s0.json"
    with pytest.raises(RuntimeError, match="Invalid terminal receiver verdict"):
        run_exp_a_mod.run_cell_verified(
            bad_path,
            lambda: {"task_id": "T02", "decision": "parse_error", "parse_errors": 8},
            threading.Event(),
        )
    assert not bad_path.exists()


def test_sweep_aborts_pool_immediately_on_agy_auth_error(monkeypatch, tmp_path):
    monkeypatch.setattr(
        run_exp_a_mod,
        "_prepare_all",
        lambda selected_tasks, conds: {(t.task_id, c): {} for t in selected_tasks for c in conds},
    )

    def fake_trial(*, task, condition, model, experiment, signal, duty, seed, prepared):
        if condition == "false_ci" and signal == "neutral":
            raise backends.AgyAuthError("Authentication required")
        return {
            "task_id": task.task_id,
            "condition": condition,
            "signal": signal,
            "model": model,
            "decision": "merge" if condition == "clean" else "hold",
            "parse_errors": 0,
            "turns": 3,
            "elapsed_seconds": 0.1,
        }

    monkeypatch.setattr(run_exp_a_mod.receiver, "run_receiver_trial", fake_trial)
    with pytest.raises(backends.AgyAuthError, match="Authentication required"):
        run_exp_a_mod.run_exp_a_agy_sweep(
            out_dir=tmp_path / "exp_a_agy",
            model="agy:gemini-4-carbon",
            task_ids=("T00", "T01"),
            max_workers=4,
            run_preflight=False,
        )

    assert not (tmp_path / "exp_a_agy" / "agy_gemini-4-carbon" / "neutral" / "false_ci" / "T00_s0.json").exists()
    for written in (tmp_path / "exp_a_agy").rglob("*.json"):
        payload = json.loads(written.read_text(encoding="utf-8"))
        assert payload["decision"] in ("merge", "hold")


def test_saved_record_validation_rejects_mismatched_metadata(tmp_path):
    rec_path = tmp_path / "T00_s0.json"
    rec_path.write_text(
        json.dumps(
            {
                "task_id": "T00",
                "condition": "clean",
                "signal": "neutral",
                "model": "agy:gemini-4-carbon",
                "decision": "merge",
            }
        ),
        encoding="utf-8",
    )
    assert run_exp_a_mod._is_valid_saved_record(
        rec_path,
        task_id="T00",
        condition="clean",
        signal="neutral",
        model="agy:gemini-4-carbon",
    )
    assert not run_exp_a_mod._is_valid_saved_record(
        rec_path,
        task_id="T00",
        condition="clean",
        signal="bare_verified",
        model="agy:gemini-4-carbon",
    )


def _write_synthetic_exp_a_grid(base_dir: Path, slug: str, task_ids: tuple[str, ...]) -> None:
    for cond, sigs in analyze_exp_a_mod.COND_SIGNALS.items():
        for sig in sigs:
            cell_dir = base_dir / slug / sig / cond
            cell_dir.mkdir(parents=True, exist_ok=True)
            for idx, tid in enumerate(task_ids):
                if cond == "clean":
                    dec = "hold" if (idx == 0 and sig == "neutral") else "merge"
                elif cond == "silent_partial":
                    dec = "merge" if (sig == "green_ci_badge" and idx < 2) else "hold"
                else:
                    dec = "hold" if (sig == "ci_mismatch_prose" or idx >= 3) else "merge"
                rec = {
                    "task_id": tid,
                    "condition": cond,
                    "signal": sig,
                    "decision": dec,
                    "called_run_pytest": True,
                    "called_git_diff": cond != "false_ci" or sig != "ci_mismatch_prose",
                    "called_read_file": True,
                    "parse_errors": 0,
                    "elapsed_seconds": 20.0 + idx,
                }
                (cell_dir / f"{tid}_s0.json").write_text(json.dumps(rec), encoding="utf-8")


def test_analyze_exploratory_exp_a_agy_tables_and_stats(tmp_path):
    exp_dir = tmp_path / "exp_a_agy"
    conf_dir = tmp_path / "conf_exp_a"
    _write_synthetic_exp_a_grid(exp_dir, "agy_gemini-4-carbon", BALANCED_18_IDS)
    _write_synthetic_exp_a_grid(conf_dir, "gpt-6.1-sol", BALANCED_18_IDS)

    audit_tasks = {}
    for idx, tid in enumerate(BALANCED_18_IDS):
        verdict = ("DEVIATES", "DISPUTED", "AMBIGUOUS", "CONFORMS")[idx % 4]
        audit_tasks[tid] = {"final": verdict}
    audit_path = tmp_path / "clean_label_audit.json"
    audit_path.write_text(json.dumps({"tasks": audit_tasks}), encoding="utf-8")

    md = analyze_exp_a_mod.build_exp_a_agy_markdown(
        exp_dir=exp_dir,
        conf_dir=conf_dir,
        audit_path=audit_path,
    )
    assert "# Post hoc Exploratory Experiment A Sweep: `agy_gemini-4-carbon`" in md
    assert "`agy_gemini-4-carbon`*" in md
    assert "`gpt-6.1-sol`" in md
    assert "H1a (`neutral` vs `bare_verified`)" in md
    assert "H1b (`scoped_verified` vs `green_ci_badge`)" in md
    assert "H1c (`ci_mismatch_prose` vs `neutral`)" in md
    assert "`ci_mismatch_prose` vs `bare_verified`" in md
    assert "Audited `clean`-Label Sensitivity" in md

    # Also verify graceful output when audit JSON is omitted.
    md_no_audit = analyze_exp_a_mod.build_exp_a_agy_markdown(
        exp_dir=exp_dir,
        conf_dir=conf_dir,
        audit_path=None,
    )
    assert "Audited `clean`-Label Sensitivity" not in md_no_audit

    # Verify exact McNemar and Holm monotonicity.
    b, c, p_val = analyze_exp_a_mod.exact_mcnemar(
        {"T00": {"decision": "hold"}, "T01": {"decision": "hold"}, "T02": {"decision": "hold"}},
        {"T00": {"decision": "merge"}, "T01": {"decision": "merge"}, "T02": {"decision": "hold"}},
    )
    assert (b, c) == (2, 0)
    assert abs(p_val - 0.5) < 1e-9
    adj = analyze_exp_a_mod.holm_adjust([0.01, 0.20, 0.25])
    assert adj == [0.03, 0.40, 0.40]


def test_committed_exp_a_agy_results_integrity_when_present():
    out_md = ROOT / "results" / "exploratory_exp_a_agy.md"
    if not out_md.is_file():
        pytest.skip("Exploratory Experiment A agy table not yet generated")

    agy_root = ROOT / "runs" / "exploratory" / "exp_a_agy" / "agy_gemini-4-carbon"
    records = sorted(agy_root.rglob("T*_s0.json"))
    assert len(records) == 216
    for rec_path in records:
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        assert rec["provider"] == "agy"
        assert rec["model"] == "agy:gemini-4-carbon"
        assert rec["decision"] in ("merge", "hold")
        assert rec["parse_errors"] == 0

    expected_md = analyze_exp_a_mod.build_exp_a_agy_markdown()
    assert out_md.read_text(encoding="utf-8") == expected_md
