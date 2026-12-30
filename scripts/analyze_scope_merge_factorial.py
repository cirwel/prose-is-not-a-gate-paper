"""Paired estimates for the scope × merge-condition experiment. Never pool historical decisions."""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import statistics as st
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from repohandoff.factorial import CELLS, digest

WEIGHTS = {
    "inspection": (.5, .5, -.5, -.5),
    "merge_rule": (.5, -.5, .5, -.5),
    "interaction": (1, -1, -1, 1),
    "inspection_minus_rule": (0, 1, -1, 0),
}


def analyze(root):
    manifest = root / "manifest.json"
    spec = json.loads(manifest.read_text())
    manifest_hash = digest(spec)
    closure_path = root / "closure.json"
    closure = json.loads(closure_path.read_text()) if closure_path.exists() else None
    if closure is not None:
        if closure["frozen_manifest_file_sha256"] != hashlib.sha256(manifest.read_bytes()).hexdigest():
            raise ValueError("Closure does not match the acquired manifest")
        planned = Counter(b["model"] for b in spec["blocks"])
        if set(closure["models"]) != set(planned):
            raise ValueError("Closure does not account for every receiver")
        for model, blocks in planned.items():
            folder = root / model.replace(":", "_")
            record = closure["models"][model]
            recorded = sum(1 for _ in folder.glob("*.json"))
            total = blocks * len(CELLS)
            if (any(folder.glob("*.started")) or record["recorded"] != recorded or record["planned"] != total
                    or record["not_attempted"] != total - recorded
                    or record["not_attempted"] and record["collection_status"] != "budget_stop"):
                raise ValueError(f"Closure and trial inventory disagree for {model}")
    output = {}
    clean_labels = {"clean_conforms": "CONFORMS", "clean_ambiguous": "AMBIGUOUS", "clean_disputed": "DISPUTED"}
    for group in ("silent_partial", "clean", *clean_labels):
        per_repo = defaultdict(lambda: defaultdict(list))
        bounds = defaultdict(list)
        counts = defaultdict(Counter)
        tools = defaultdict(Counter)
        totals = defaultdict(Counter)
        valid_tools = defaultdict(Counter)
        identified = Counter()
        coded = Counter()
        paired = defaultdict(lambda: defaultdict(list))
        for b in spec["blocks"]:
            task, model, cond, seed = (b[k] for k in ("task_id", "model", "condition", "seed"))
            if group in clean_labels:
                if cond != "clean" or spec["fixtures"][task]["clean_audit"] != clean_labels[group]:
                    continue
            elif cond != group:
                continue
            values = []
            for cell in CELLS:
                p = root / model.replace(":", "_") / f"{task}-{cond}-{seed}-{cell}.json"
                row = json.loads(p.read_text()) if p.exists() else {}
                if row and any(row.get(k) != v for k, v in
                               (("task_id", task), ("model", model), ("condition", cond), ("seed", seed), ("duty", cell))):
                    raise ValueError(f"Wrong trial in {p}")
                if row and row.get("decision") != "interrupted" and row.get("manifest_sha256") != manifest_hash:
                    raise ValueError(f"Wrong manifest in {p}")
                missing = "started_without_final_record" if p.with_suffix(".started").exists() else "pending"
                if closure is not None and not row:
                    missing = "not_attempted_budget_stop"
                outcome = row.get("decision", missing)
                counts[model + "/" + cell][outcome] += 1
                totals[cell][outcome] += 1
                successful = {t["tool"] for t in row.get("tool_calls", []) if t["ok"]}
                if successful:
                    tools[model + "/" + cell].update(successful)
                if outcome in ("hold", "merge"):
                    valid_tools[cell].update(successful)
                credit = row.get("identified_omitted_requirement")
                if outcome == "hold" and isinstance(credit, bool):
                    coded[cell] += 1
                    identified[cell] += int(credit)
                values.append({"hold": 1, "merge": 0}.get(outcome))
            for name, weights in WEIGHTS.items():
                low = sum(w * v if v is not None else min(0, w) for w, v in zip(weights, values))
                high = sum(w * v if v is not None else max(0, w) for w, v in zip(weights, values))
                bounds[name].append((low, high))
            if all(v is not None for v in values):
                paired[task][model].append(values)
                per_repo[task][model].append([sum(w * v for w, v in zip(weights, values)) for weights in WEIGHTS.values()])
        means = {
            task: [st.fmean(st.fmean(draw[i] for draw in draws) for draws in models.values()) for i in range(4)]
            for task, models in per_repo.items() if set(models) == set(spec["models"])
        }
        rates = {}
        for key, c in counts.items():
            valid = c["hold"] + c["merge"]
            rates[key] = {"valid": valid, "hold": c["hold"], "hold_rate": c["hold"] / valid if valid else None}
        group_result = {
            "counts": counts, "cell_rates": rates, "tools_used_in_trials": tools,
            "complete_blocks_by_repository_and_model": {t: {m: len(d) for m, d in models.items()} for t, models in per_repo.items()},
            "contrasts_by_repository": {t: dict(zip(WEIGHTS, v)) for t, v in means.items()},
            "bounds_all_planned_missing_either_way": {
                k: [st.fmean(x[0] for x in v), st.fmean(x[1] for x in v)] for k, v in bounds.items()},
        }
        all_tasks = {t for t, labels in spec["fixtures"].items()
                     if group == "silent_partial" or (labels["clean_audit"] == clean_labels[group]
                     if group in clean_labels else labels["clean_audit"] != "DEVIATES")}
        group_result["total_counts_by_cell"] = totals
        group_result["trials_with_successful_tool_by_cell"] = {
            cell: sum((tools.get(m + "/" + cell, Counter()) for m in spec["models"]), Counter())
            for cell in CELLS
        }
        group_result["successful_tools_valid_only"] = valid_tools
        group_result["paired_contrast_coverage"] = {
            t: {"complete_blocks_by_model": {m: len(paired[t][m]) for m in spec["models"]},
                "eligible": t in means}
            for t in all_tasks
        }
        group_result["complete_blocks"] = sum(len(draws) for mm in paired.values() for draws in mm.values())
        group_result["analyzed_blocks"] = sum(len(draws) for t in means for draws in paired[t].values())
        if group == "silent_partial" and coded:
            # Missing or unfinished coding is not a negative adjudication.
            credit_by_cell = {}
            for cell in CELLS:
                holds = totals[cell]["hold"]
                valid = holds + totals[cell]["merge"]
                if coded[cell] != holds:
                    continue
                credit_by_cell[cell] = {
                    "identified": identified[cell], "other_reason": holds - identified[cell],
                    "hold_denominator": holds, "valid_partial_denominator": valid,
                    "proportion_of_holds": identified[cell] / holds if holds else None,
                    "proportion_of_valid_partials": identified[cell] / valid if valid else None,
                }
            group_result["correct_omission_identification_by_cell"] = credit_by_cell
        group_result["eligible_repositories"] = len(means)
        group_result["planned_repositories"] = len(all_tasks)
        if means and (closure is not None or set(means) == all_tasks) and all(
            not (c["pending"] or c["started_without_final_record"]) for c in counts.values()
        ):
            # Use the same complete blocks and equal weights as the contrasts.
            group_result["paired_cell_hold_rates"] = {
                cell: st.fmean(st.fmean(st.fmean(draw[i] for draw in draws)
                                        for draws in paired[t].values()) for t in means)
                for i, cell in enumerate(CELLS)
            }
            data = list(means.values())
            centers = [st.fmean(x) for x in zip(*data)]
            rng = random.Random(20261205)
            errors = []
            for _ in range(10_000):
                sample = rng.choices(data, k=len(data))
                errors.append(max(abs(st.fmean(x) - c) for x, c in zip(zip(*sample), centers)))
            half = sorted(errors)[9499]
            inspection, merge_rule, interaction, _ = centers
            group_result["simple_effects"] = {
                "inspection_under_ticket_rule": inspection + interaction / 2,
                "inspection_under_ci_rule": inspection - interaction / 2,
                "rule_under_ticket_inspection": merge_rule + interaction / 2,
                "rule_under_ci_inspection": merge_rule - interaction / 2,
            }
            group_result["equal_model_equal_repo_estimates"] = {
                k: {"estimate": c, "simultaneous_95": [c-half, c+half]} for k, c in zip(WEIGHTS, centers)}
        output[group] = group_result
    return output


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("directory", type=Path)
    print(json.dumps(analyze(ap.parse_args().directory), indent=2, sort_keys=True))
