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
