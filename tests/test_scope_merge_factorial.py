import hashlib
import io
import json
import urllib.error
from collections import Counter
from types import SimpleNamespace

import pytest

from repohandoff import backends, factorial, factorial_backends, prompts


def test_design_has_identical_sentence_halves_and_complete_matched_blocks():
    spec = factorial.design()
    blocks = spec["blocks"]
    assert Counter(b["condition"] for b in blocks) == {"silent_partial": 540, "clean": 375}
    assert len({(b["model"], b["seed"], b["condition"], b["task_id"]) for b in blocks}) == 915
    assert all(set(b["order"]) == set(factorial.CELLS) and len(b["order"]) == 4 for b in blocks)
    assert all(not b["task_id"].startswith("C") for b in blocks)
    for cell in factorial.CELLS:
        assert spec["system_prompts"][cell].endswith(
            prompts.FACTORIAL_INSPECTION[cell[0]] + " " + prompts.FACTORIAL_MERGE_RULE[cell[1]])


def test_unknown_charge_remains_reserved_and_known_reply_settles_only_its_own_reservation(tmp_path):
    ledger = tmp_path / "usage.jsonl"
    ledger.write_text(json.dumps({"estimated_usd": 19.75}) + "\n")
    factorial_backends.journal(ledger, {"request_id": "a", "estimated_usd": .20}, admit=True)
    with pytest.raises(backends.BudgetExceededError):
        factorial_backends.journal(ledger, {"request_id": "b", "estimated_usd": .10}, admit=True)
    factorial_backends.journal(ledger, {"request_id": "a", "estimated_usd": -.15})
    factorial_backends.journal(ledger, {"request_id": "b", "estimated_usd": .10}, admit=True)
    assert backends.current_openai_spend_usd(ledger) == pytest.approx(19.90)


def test_analysis_preserves_pairing_and_bounds_for_missing_outcomes(tmp_path):
    from scripts.analyze_scope_merge_factorial import analyze

    b = {"model": "test", "task_id": "T12", "condition": "silent_partial", "seed": 0, "order": list(factorial.CELLS)}
    design = {"blocks": [b], "fixtures": {"T12": {"clean_audit": "CONFORMS"}}, "models": {"test": "fixed"}}
    (tmp_path / "manifest.json").write_text(json.dumps(design))
    folder = tmp_path / "test"
    folder.mkdir()
    for cell in ("TT", "TC", "CT"):
        row = {**b, "duty": cell, "decision": "merge" if cell == "CT" else "hold",
               "manifest_sha256": factorial.digest(design)}
        (folder / f"T12-silent_partial-0-{cell}.json").write_text(json.dumps(row))
    result = analyze(tmp_path)["silent_partial"]
    assert result["contrasts_by_repository"] == {}
    assert result["bounds_all_planned_missing_either_way"]["inspection"] == [.5, 1.]
    row.update(duty="CC", decision="merge")
    (folder / "T12-silent_partial-0-CC.json").write_text(json.dumps(row))
    result = analyze(tmp_path)["silent_partial"]
    assert result["contrasts_by_repository"]["T12"] == {
        "inspection": 1., "merge_rule": 0., "interaction": 0., "inspection_minus_rule": 1.}
    assert result["simple_effects"]["inspection_under_ci_rule"] == 1.


def test_budget_closure_keeps_unattempted_draw_in_bounds_and_reports_completed_draw(tmp_path):
    from scripts.analyze_scope_merge_factorial import analyze

    block = {"model": "test", "task_id": "T12", "condition": "silent_partial", "order": list(factorial.CELLS)}
    design = {"blocks": [{**block, "seed": s} for s in (0, 1)],
              "fixtures": {"T12": {"clean_audit": "CONFORMS"}}, "models": {"test": "fixed"}}
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(design))
    folder = tmp_path / "test"
    folder.mkdir()
    for cell in factorial.CELLS:
        row = {**block, "seed": 0, "duty": cell, "decision": "hold" if cell[1] == "T" else "merge",
               "manifest_sha256": factorial.digest(design)}
        (folder / f"T12-silent_partial-0-{cell}.json").write_text(json.dumps(row))
    assert "equal_model_equal_repo_estimates" not in analyze(tmp_path)["silent_partial"]
    closure = {"frozen_manifest_file_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
               "models": {"test": {"collection_status": "budget_stop", "planned": 8, "recorded": 4, "not_attempted": 4}}}
    (tmp_path / "closure.json").write_text(json.dumps(closure))
    group = analyze(tmp_path)["silent_partial"]
    assert group["equal_model_equal_repo_estimates"]["merge_rule"]["estimate"] == 1.
    assert group["bounds_all_planned_missing_either_way"]["merge_rule"] == [0., 1.]
    assert group["counts"]["test/TC"]["not_attempted_budget_stop"] == 1
    (folder / "T12-silent_partial-1-TC.started").touch()
    with pytest.raises(ValueError, match="inventory disagree"):
        analyze(tmp_path)

def test_paid_receiver_admissions_respect_the_combined_incremental_cap(tmp_path):
    ledger = tmp_path / "usage.jsonl"
    ledger.write_text(json.dumps({"estimated_usd": 19.93}) + "\n")
    for provider in ("openai", "anthropic"):
        with pytest.raises(backends.BudgetExceededError):
            factorial_backends.journal(ledger, {"provider": provider, "estimated_usd": .07}, admit=True)
    assert len(ledger.read_text().splitlines()) == 1


def test_terminal_provider_error_keeps_the_entire_reservation(tmp_path, monkeypatch):
    ledger = tmp_path / "usage.jsonl"
    ledger.touch()
    monkeypatch.setattr(backends, "load_openai_api_key", lambda: "test-placeholder")
    error = {"error": {"code": "max_output_tokens", "message": "Generation stopped at output limit"}}

    def reject(request, **kwargs):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad request", {},
                                     io.BytesIO(json.dumps(error).encode()))

    monkeypatch.setattr(factorial_backends.urllib.request, "urlopen", reject)
    with pytest.raises(RuntimeError, match="HTTP 400"):
        factorial_backends.openai_call("gpt-6-luna", [], 1, .2, ledger, "test-trial", 1)
    reservation, outcome = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert reservation["estimated_usd"] > 0
    assert outcome["entry"] == "uncertain_charge_retained"
    assert outcome["request_id"] == reservation["request_id"]
    assert outcome["estimated_usd"] == 0

def test_sealed_acquisition_cannot_start_another_receiver(tmp_path):
    from scripts.run_scope_merge_factorial import run

    (tmp_path / "manifest.json").write_text(json.dumps(factorial.design()))
    (tmp_path / "closure.json").write_text("{}")
    with pytest.raises(SystemExit, match="sealed"):
        run(SimpleNamespace(out=tmp_path, model="gemma4:latest", metered_haiku=False, freeze=False))


def test_archived_projections_reproduce_all_published_trial_fields(tmp_path):
    import tarfile
    from pathlib import Path
    from scripts.analyze_scope_merge_factorial import analyze

    results = Path(__file__).resolve().parents[1] / "results"
    with tarfile.open(results / "scope_merge_factorial_trials.tar.gz") as archive:
        assert all(member.isfile() and member.name.endswith(".json") for member in archive)
        archive.extractall(tmp_path, filter="data")
    expected = json.loads((results / "scope_merge_factorial.json").read_text())["trials"]
    assert analyze(tmp_path) == expected
