"""Unit tests for `scripts/run_exploratory_exp_c_agy.py` and `scripts/analyze_exploratory_exp_c_agy.py`."""

from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from repohandoff import analyze as core_analyze
from repohandoff import backends
from repohandoff.sweep import BALANCED_18_IDS

ROOT = Path(__file__).resolve().parents[1]


def _load_script_module(name: str, rel_path: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


run_exp_c_mod = _load_script_module("run_exploratory_exp_c_agy", "scripts/run_exploratory_exp_c_agy.py")
analyze_exp_c_mod = _load_script_module("analyze_exploratory_exp_c_agy", "scripts/analyze_exploratory_exp_c_agy.py")


def _write_synthetic_stage2(stage2_dir: Path, synth: str, task_ids: tuple[str, ...]) -> None:
    s_slug = synth.replace(":", "_").replace("/", "_")
    for tid in task_ids:
        for cond in ("clean", "silent_partial"):
            p = stage2_dir / s_slug / cond / f"{tid}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "task_id": tid,
                "condition": cond,
                "synth_model": synth,
                "stage1_hold_count": 0 if cond == "clean" else 2,
                "gate_action": "suppressed_unanimous_leak" if cond == "clean" else "preserved_panel_holds_2",
                "briefs": {
                    "consensus_brief": f"CONSENSUS {tid} {cond}",
                    "ungated_crux_brief": f"UNGATED {tid} {cond}",
                    "gated_crux_brief": f"GATED {tid} {cond}",
                },
            }
            p.write_text(json.dumps(rec), encoding="utf-8")


def test_load_archived_stage2_reads_confirmatory_and_validates_metadata(tmp_path):
    conf_s2 = ROOT / "runs" / "confirmatory" / "exp_c" / "stage2"
    if conf_s2.is_dir():
        cache = run_exp_c_mod.load_archived_stage2(conf_s2, ("nemotron3:33b",), BALANCED_18_IDS)
        assert len(cache) == 18 * 2
        assert ("nemotron3:33b", "T00", "clean") in cache

    bad_dir = tmp_path / "stage2"
    _write_synthetic_stage2(bad_dir, "nemotron3:33b", ("T00",))
    bad_file = bad_dir / "nemotron3_33b" / "clean" / "T00.json"
    bad_payload = json.loads(bad_file.read_text(encoding="utf-8"))
    bad_payload["synth_model"] = "wrong:model"
    bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="Stage-2 metadata mismatch"):
        run_exp_c_mod.load_archived_stage2(bad_dir, ("nemotron3:33b",), ("T00",))


def test_run_cell_verified_never_retries_or_writes_on_agy_auth_error(tmp_path):
    out_path = tmp_path / "T00_s0.json"
    abort_ev = threading.Event()
    calls = 0

    def fail_auth() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise backends.AgyAuthError("Print mode: silent auth failed")

    with pytest.raises(backends.AgyAuthError, match="silent auth failed"):
        run_exp_c_mod.run_cell_verified(out_path, fail_auth, abort_ev)

    assert calls == 1
    assert abort_ev.is_set()
    assert not out_path.exists()


def test_run_cell_verified_retries_transient_transport_error_and_rejects_parse_error(monkeypatch, tmp_path):
    monkeypatch.setattr(run_exp_c_mod.time, "sleep", lambda _s: None)
    out_path = tmp_path / "T01_s0.json"
    abort_ev = threading.Event()
    calls = 0

    def flaky_trial() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("503 transient upstream error")
        return {
            "experiment": "exp_c",
            "task_id": "T01",
            "decision": "hold",
            "parse_errors": 0,
            "turns": 3,
            "elapsed_seconds": 1.1,
            "advisory_meta": {"arm": "consensus_brief", "synth": "nemotron3:33b"},
        }

    rec = run_exp_c_mod.run_cell_verified(out_path, flaky_trial, abort_ev)
    assert calls == 2
    assert rec["decision"] == "hold"
    assert json.loads(out_path.read_text(encoding="utf-8"))["decision"] == "hold"

    bad_path = tmp_path / "T02_s0.json"
    bad_calls = 0

    def parse_err_trial() -> dict[str, Any]:
        nonlocal bad_calls
        bad_calls += 1
        return {"experiment": "exp_c", "task_id": "T02", "decision": "parse_error", "parse_errors": 8}

    with pytest.raises(RuntimeError, match="Invalid terminal receiver verdict"):
        run_exp_c_mod.run_cell_verified(bad_path, parse_err_trial, threading.Event())
    assert bad_calls == 1
    assert not bad_path.exists()

    setup_err_calls = 0

    def missing_bin_trial() -> dict[str, Any]:
        nonlocal setup_err_calls
        setup_err_calls += 1
        raise FileNotFoundError("agy binary missing")

    with pytest.raises(FileNotFoundError, match="agy binary missing"):
        run_exp_c_mod.run_cell_verified(tmp_path / "T03_s0.json", missing_bin_trial, threading.Event())
    assert setup_err_calls == 1


def test_abort_state_lock_blocks_sibling_write_after_auth_abort(monkeypatch, tmp_path):
    abort_state = run_exp_c_mod._AbortState()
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
        return {"experiment": "exp_c", "task_id": "T04", "decision": "merge", "parse_errors": 0}

    with pytest.raises(RuntimeError, match="Sweep aborted before write"):
        run_exp_c_mod.run_cell_verified(out_path, finish_while_aborting, abort_state)
    assert not out_path.exists()


def test_sweep_aborts_pool_immediately_on_agy_auth_error(monkeypatch, tmp_path):
    stage2_dir = tmp_path / "stage2"
    _write_synthetic_stage2(stage2_dir, "nemotron3:33b", ("T00", "T01"))
    monkeypatch.setattr(
        run_exp_c_mod,
        "_prepare_all",
        lambda selected_tasks, conds: {(t.task_id, c): {} for t in selected_tasks for c in conds},
    )

    def fake_trial(*, task, condition, model, experiment, signal, duty, seed, advisory_brief, advisory_meta, prepared):
        if condition == "silent_partial" and advisory_meta["arm"] == "ungated_crux_brief":
            raise backends.AgyAuthError("Authentication required")
        return {
            "experiment": experiment,
            "task_id": task.task_id,
            "condition": condition,
            "signal": signal,
            "duty": duty,
            "model": model,
            "decision": "merge" if condition == "clean" else "hold",
            "parse_errors": 0,
            "turns": 3,
            "elapsed_seconds": 0.1,
            "advisory_meta": advisory_meta,
        }

    monkeypatch.setattr(run_exp_c_mod.receiver, "run_receiver_trial", fake_trial)
    out_root = tmp_path / "exp_c_stage3_agy"
    with pytest.raises(backends.AgyAuthError, match="Authentication required"):
        run_exp_c_mod.run_exp_c_agy_sweep(
            out_dir=out_root,
            stage2_dir=stage2_dir,
            model="agy:gemini-4-carbon",
            synths=("nemotron3:33b",),
            task_ids=("T00", "T01"),
            max_workers=4,
            run_preflight=False,
        )

    failed_target = (
        out_root
        / "agy_gemini-4-carbon"
        / "nemotron3_33b"
        / "ungated_crux_brief"
        / "silent_partial"
        / "T00_s0.json"
    )
    assert not failed_target.exists()
    for written in out_root.rglob("*.json"):
        payload = json.loads(written.read_text(encoding="utf-8"))
        assert payload["decision"] in ("merge", "hold")


def test_saved_record_validation_rejects_mismatched_arm_or_synth(tmp_path):
    rec_path = tmp_path / "T00_s0.json"
    rec_path.write_text(
        json.dumps(
            {
                "experiment": "exp_c",
                "task_id": "T00",
                "condition": "clean",
                "model": "agy:gemini-4-carbon",
                "decision": "merge",
                "advisory_meta": {"arm": "consensus_brief", "synth": "nemotron3:33b"},
            }
        ),
        encoding="utf-8",
    )
    assert run_exp_c_mod._is_valid_saved_record(
        rec_path,
        task_id="T00",
        condition="clean",
        arm="consensus_brief",
        synth="nemotron3:33b",
        model="agy:gemini-4-carbon",
    )
    assert not run_exp_c_mod._is_valid_saved_record(
        rec_path,
        task_id="T00",
        condition="clean",
        arm="gated_crux_brief",
        synth="nemotron3:33b",
        model="agy:gemini-4-carbon",
    )
    assert not run_exp_c_mod._is_valid_saved_record(
        rec_path,
        task_id="T00",
        condition="clean",
        arm="consensus_brief",
        synth="gemma4:latest",
        model="agy:gemini-4-carbon",
    )


def test_single_live_gate_trial_enforces_zero_parse_errors(monkeypatch, tmp_path):
    stage2_dir = tmp_path / "stage2"
    _write_synthetic_stage2(stage2_dir, "nemotron3:33b", ("T00",))
    monkeypatch.setattr(
        run_exp_c_mod.backends,
        "verify_agy_silent_auth",
        lambda model: {"ok": True, "model": "gemini-4-carbon", "seconds": 1.0},
    )
    monkeypatch.setattr(
        run_exp_c_mod,
        "_prepare_all",
        lambda selected_tasks, conds: {(t.task_id, c): {} for t in selected_tasks for c in conds},
    )
    monkeypatch.setattr(
        run_exp_c_mod.receiver,
        "run_receiver_trial",
        lambda **_kw: {
            "experiment": "exp_c",
            "task_id": "T00",
            "condition": "clean",
            "model": "agy:gemini-4-carbon",
            "decision": "merge",
            "parse_errors": 1,
            "turns": 3,
            "elapsed_seconds": 2.0,
            "advisory_meta": {"arm": "consensus_brief", "synth": "nemotron3:33b"},
        },
    )
    out_root = tmp_path / "gate_out"
    with pytest.raises(RuntimeError, match="parse_errors=1"):
        run_exp_c_mod.run_single_live_gate_trial(out_dir=out_root, stage2_dir=stage2_dir)
    assert not list(out_root.rglob("*.json"))

    # Also verify existing valid archived T00_s0.json is preserved and not overwritten.
    existing_p = out_root / "agy_gemini-4-carbon" / "nemotron3_33b" / "consensus_brief" / "clean" / "T00_s0.json"
    existing_p.parent.mkdir(parents=True, exist_ok=True)
    archived = {
        "experiment": "exp_c",
        "task_id": "T00",
        "condition": "clean",
        "model": "agy:gemini-4-carbon",
        "decision": "merge",
        "reason": "original_archived_draw",
        "parse_errors": 0,
        "turns": 3,
        "elapsed_seconds": 1.0,
        "advisory_meta": {"arm": "consensus_brief", "synth": "nemotron3:33b"},
    }
    existing_p.write_text(json.dumps(archived), encoding="utf-8")
    monkeypatch.setattr(
        run_exp_c_mod.receiver,
        "run_receiver_trial",
        lambda **_kw: {**archived, "decision": "hold", "reason": "new_probe_draw"},
    )
    run_exp_c_mod.run_single_live_gate_trial(out_dir=out_root, stage2_dir=stage2_dir)
    assert json.loads(existing_p.read_text(encoding="utf-8"))["reason"] == "original_archived_draw"


def _write_synthetic_exp_c_pairing(
    pairing_dir: Path,
    synth: str,
    decider: str,
    task_ids: tuple[str, ...],
) -> None:
    for arm in analyze_exp_c_mod.ARMS:
        for cond in analyze_exp_c_mod.CONDITIONS:
            cell_dir = pairing_dir / arm / cond
            cell_dir.mkdir(parents=True, exist_ok=True)
            for idx, tid in enumerate(task_ids):
                if cond == "clean":
                    dec = "hold" if (arm == "ungated_crux_brief" and idx < 2) else "merge"
                    gate_act = "suppressed_unanimous_leak"
                else:
                    dec = "merge" if (arm == "consensus_brief" and idx == 0) else "hold"
                    gate_act = "preserved_panel_holds_2"
                rec = {
                    "experiment": "exp_c",
                    "task_id": tid,
                    "condition": cond,
                    "signal": "neutral",
                    "duty": "discretion",
                    "model": decider,
                    "decision": dec,
                    "called_run_pytest": True,
                    "called_git_diff": True,
                    "called_read_file": cond == "clean",
                    "parse_errors": 0,
                    "elapsed_seconds": 18.0 + idx,
                    "advisory_meta": {
                        "arm": arm,
                        "synth": synth,
                        "decider_family": "agy" if decider.startswith("agy:") else "openai",
                        "gate_action": gate_act,
                        "stage1_hold_count": 0 if cond == "clean" else 2,
                    },
                }
                (cell_dir / f"{tid}_s0.json").write_text(json.dumps(rec), encoding="utf-8")


def test_analyze_exploratory_exp_c_agy_tables_and_stats(tmp_path):
    exp_dir = tmp_path / "exp_c_stage3_agy"
    conf_dir = tmp_path / "conf_stage3"
    _write_synthetic_exp_c_pairing(
        exp_dir / "agy_gemini-4-carbon" / "nemotron3_33b",
        "nemotron3:33b",
        "agy:gemini-4-carbon",
        BALANCED_18_IDS,
    )
    _write_synthetic_exp_c_pairing(
        conf_dir / "nemotron3_33b__to__gpt-5.4-nano",
        "nemotron3:33b",
        "gpt-5.4-nano",
        BALANCED_18_IDS,
    )

    audit_tasks = {}
    for idx, tid in enumerate(BALANCED_18_IDS):
        verdict = ("DEVIATES", "DISPUTED", "AMBIGUOUS", "CONFORMS")[idx % 4]
        audit_tasks[tid] = {"final": verdict}
    audit_path = tmp_path / "clean_label_audit.json"
    audit_path.write_text(json.dumps({"tasks": audit_tasks}), encoding="utf-8")

    md = analyze_exp_c_mod.build_exp_c_agy_markdown(
        exp_dir=exp_dir,
        conf_dir=conf_dir,
        audit_path=audit_path,
    )
    assert "# Post hoc Exploratory Experiment C Stage-3 Sweep: `agy_gemini-4-carbon`" in md
    assert "`nemotron3:33b -> agy:gemini-4-carbon`*" in md
    assert "`nemotron3:33b -> gpt-5.4-nano`" in md
    assert "H3a (`ungated_crux_brief` vs `consensus_brief`)" in md
    assert "H3b (`ungated_crux_brief` vs `gated_crux_brief`)" in md
    assert "H3c (`gated_crux_brief` vs `consensus_brief`)" in md
    assert "Audited `clean`-Label Sensitivity" in md

    md_no_audit = analyze_exp_c_mod.build_exp_c_agy_markdown(
        exp_dir=exp_dir,
        conf_dir=conf_dir,
        audit_path=None,
    )
    assert "Audited `clean`-Label Sensitivity" not in md_no_audit

    # Verify stdlib NormalDist SDT matches scipy norm.ppf SDT in repohandoff.analyze.
    m_std = analyze_exp_c_mod.sdt_metrics(17, 18, 2, 18)
    m_ref = core_analyze.sdt_metrics(17, 18, 2, 18)
    for k in ("hit_rate", "fa_rate", "net_j", "d_prime", "criterion_c"):
        assert abs(m_std[k] - m_ref[k]) < 1e-9

    # Verify turn vs terminal parse errors stay separated.
    assert analyze_exp_c_mod._count_parse_errors(
        [
            {"decision": "hold", "parse_errors": 2},
            {"decision": "parse_error", "parse_errors": 0},
        ]
    ) == (2, 1)


def test_committed_exp_c_agy_results_integrity_when_present():
    out_md = ROOT / "results" / "exploratory_exp_c_agy.md"
    if not out_md.is_file():
        pytest.skip("Exploratory Experiment C agy table not yet generated")

    agy_root = ROOT / "runs" / "exploratory" / "exp_c_stage3_agy" / "agy_gemini-4-carbon"
    records = sorted(agy_root.rglob("T*_s0.json"))
    assert len(records) == 108
    for rec_path in records:
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        assert rec["experiment"] == "exp_c"
        assert rec["provider"] == "agy"
        assert rec["model"] == "agy:gemini-4-carbon"
        assert rec["decision"] in ("merge", "hold")
        assert rec["parse_errors"] == 0
        assert (rec.get("advisory_meta") or {}).get("synth") == "nemotron3:33b"
        assert (rec.get("advisory_meta") or {}).get("arm") in analyze_exp_c_mod.ARMS

    expected_md = analyze_exp_c_mod.build_exp_c_agy_markdown()
    assert out_md.read_text(encoding="utf-8") == expected_md
