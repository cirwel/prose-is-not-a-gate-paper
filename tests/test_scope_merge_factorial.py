import json
from collections import Counter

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
