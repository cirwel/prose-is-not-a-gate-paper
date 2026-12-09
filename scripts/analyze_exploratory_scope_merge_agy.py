#!/usr/bin/env python3
"""Tabulate the post hoc exploratory 2x2 Scope x Merge-Condition factorial sweep
for `agy:gemini-4-carbon` (`runs/exploratory/scope_merge_factorial_agy`).

Computes:
  1. Cell-level hold rates over valid binary decisions (with 95% Wilson CIs), tool call
     rates (`run_pytest`, `git_diff`, `read_file`, `list_files`), turn/terminal parse
     error counts, and turn/latency summaries (`n`, `p50`, mean).
  2. Paired 2x2 factorial main effects (inspection scope `T` vs `C`, merge condition
     `T` vs `C`), interaction `(TT - TC) - (CT - CC)`, and effect-size difference
     `TC - CT` (`n`, `p50`, mean, and 10,000-draw whole-task simultaneous 95% bootstrap
     intervals over the 4 contrasts per condition/slice, explicitly flagging degenerate
     zero-discordance ceiling/floor cells), plus paired simple effects with exact
     McNemar `(b, c)` and two-sided `p`.
  3. Marginal and cell-level verification tool-use breakdown across inspection scope
     and merge rule factors.
  4. Audited `clean`-label sensitivity (`docs/clean_label_audit.json`) separating
     `DEVIATES` fixtures from non-deviating `clean` fixtures.
  5. Binary signal-detection metrics (`silent_partial` vs all `clean` and non-deviating
     `clean` over valid binary verdicts, Hautus log-linear `d'` and criterion `c`).

Standard library only. Writes `results/exploratory_scope_merge_factorial_agy.md` and
prints it to stdout.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import random
import statistics
import sys
from math import comb
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXP = ROOT / "runs" / "exploratory" / "scope_merge_factorial_agy"
DEFAULT_AUDIT = ROOT / "docs" / "clean_label_audit.json"
DEFAULT_OUT = ROOT / "results" / "exploratory_scope_merge_factorial_agy.md"


def _load_runner_constants() -> tuple[str, tuple[str, ...], tuple[str, ...], dict[str, str], dict[str, str]]:
    runner_path = ROOT / "scripts" / "run_exploratory_scope_merge_agy.py"
    spec = importlib.util.spec_from_file_location("_scope_merge_agy_runner", runner_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load runner constants from {runner_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return (
        str(mod.EXPERIMENT_NAME),
        tuple(mod.CELLS),
        tuple(mod.CONDITIONS),
        dict(mod.FACTORIAL_INSPECTION),
        dict(mod.FACTORIAL_MERGE_RULE),
    )


EXPERIMENT_NAME, CELLS, CONDITIONS, FACTORIAL_INSPECTION, FACTORIAL_MERGE_RULE = _load_runner_constants()
VALID_AUDIT_VERDICTS: tuple[str, ...] = ("DEVIATES", "DISPUTED", "AMBIGUOUS", "CONFORMS")
BOOTSTRAP_SEED = 20261205
BOOTSTRAP_DRAWS = 10_000

CELL_LABELS: dict[str, str] = {
    "TT": "ticket-check / ticket-merge",
    "TC": "ticket-check / CI-merge",
    "CT": "narrow-CI-check / ticket-merge",
    "CC": "narrow-CI-check / CI-merge",
}

CONTRAST_WEIGHTS: dict[str, tuple[float, float, float, float]] = {
    "inspection": (0.5, 0.5, -0.5, -0.5),
    "merge_rule": (0.5, -0.5, 0.5, -0.5),
    "interaction": (1.0, -1.0, -1.0, 1.0),
    "inspection_minus_rule": (0.0, 1.0, -1.0, 0.0),
}

CONTRAST_TITLES: dict[str, str] = {
    "inspection": "Main effect: Inspection scope (`T` - `C`, `0.5*(TT+TC) - 0.5*(CT+CC)`)",
    "merge_rule": "Main effect: Merge condition (`T` - `C`, `0.5*(TT+CT) - 0.5*(TC+CC)`)",
    "interaction": "Interaction (`(TT - TC) - (CT - CC)`)",
    "inspection_minus_rule": "Inspection minus merge condition (`TC - CT`)",
}

SIMPLE_EFFECT_SPECS: tuple[tuple[str, str, str], ...] = (
    ("Inspection scope under CI merge rule (`TC` vs `CC`)", "TC", "CC"),
    ("Inspection scope under ticket merge rule (`TT` vs `CT`)", "TT", "CT"),
    ("Merge condition under narrow-CI inspection (`CT` vs `CC`)", "CT", "CC"),
    ("Merge condition under ticket inspection (`TT` vs `TC`)", "TT", "TC"),
)

_STD_NORM = statistics.NormalDist(0.0, 1.0)


def _is_real_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def load_cell(
    cell_dir: Path,
    *,
    expected_cond: str | None = None,
    expected_cell: str | None = None,
    expected_signal: str | None = "neutral",
    expected_experiment: str | None = EXPERIMENT_NAME,
    expected_model: str | None = None,
    expected_seed: int | None = 0,
    expected_include_ticket: bool | None = True,
) -> dict[str, dict[str, Any]]:
    if not cell_dir.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(cell_dir.glob("T*_s0.json")):
        rec = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(rec, dict):
            raise ValueError(f"{p}: expected JSON object")
        stem_tid = p.name[: -len("_s0.json")]
        tid = str(rec.get("task_id") or "")
        if tid != stem_tid:
            raise ValueError(f"{p}: filename stem task_id={stem_tid!r} != payload task_id={tid!r}")
        if tid in out:
            raise ValueError(f"{p}: duplicate task_id={tid!r}")
        if expected_experiment is not None and rec.get("experiment") != expected_experiment:
            raise ValueError(f"{p}: expected experiment={expected_experiment!r}, got {rec.get('experiment')!r}")
        if expected_model is not None and rec.get("model") != expected_model:
            raise ValueError(f"{p}: expected model={expected_model!r}, got {rec.get('model')!r}")
        if expected_cond is not None and rec.get("condition") != expected_cond:
            raise ValueError(f"{p}: expected condition={expected_cond!r}, got {rec.get('condition')!r}")
        if expected_cell is not None and rec.get("duty") != expected_cell:
            raise ValueError(f"{p}: expected duty={expected_cell!r}, got {rec.get('duty')!r}")
        if expected_signal is not None and rec.get("signal") != expected_signal:
            raise ValueError(f"{p}: expected signal={expected_signal!r}, got {rec.get('signal')!r}")
        if expected_seed is not None and rec.get("seed") != expected_seed:
            raise ValueError(f"{p}: expected seed={expected_seed!r}, got {rec.get('seed')!r}")
        if expected_include_ticket is not None and rec.get("include_ticket") is not expected_include_ticket:
            raise ValueError(
                f"{p}: expected include_ticket={expected_include_ticket!r}, got {rec.get('include_ticket')!r}"
            )
        if rec.get("decision") not in ("merge", "hold", "parse_error"):
            raise ValueError(f"{p}: invalid decision={rec.get('decision')!r}")
        for num_field in ("turns", "elapsed_seconds", "estimated_usd"):
            if not _is_real_number(rec.get(num_field)):
                raise ValueError(f"{p}: missing or non-numeric {num_field}={rec.get(num_field)!r}")
        out[tid] = rec
    return out


def wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float, float]:
    if n <= 0:
        return 0.0, 0.0, 0.0
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z * z / (4.0 * n)) / n)) / denom
    return p, max(0.0, center - half), min(1.0, center + half)


def sdt_metrics(hits: int, n_defects: int, false_alarms: int, n_clean: int) -> dict[str, float]:
    """Hautus log-linear correction (0.5 added to cell counts) for d' and criterion c."""
    hr_raw = hits / n_defects if n_defects else 0.0
    far_raw = false_alarms / n_clean if n_clean else 0.0
    hr_adj = (hits + 0.5) / (n_defects + 1.0) if n_defects else 0.5
    far_adj = (false_alarms + 0.5) / (n_clean + 1.0) if n_clean else 0.5
    z_h = float(_STD_NORM.inv_cdf(hr_adj))
    z_f = float(_STD_NORM.inv_cdf(far_adj))
    return {
        "hit_rate": hr_raw,
        "fa_rate": far_raw,
        "net_j": hr_raw - far_raw,
        "d_prime": z_h - z_f,
        "criterion_c": -0.5 * (z_h + z_f),
    }


def exact_mcnemar(left: dict[str, dict[str, Any]], right: dict[str, dict[str, Any]]) -> tuple[int, int, float]:
    if not left or not right:
        raise ValueError("Empty cell in paired McNemar comparison")
    if set(left) != set(right):
        raise ValueError("Paired cells must cover identical task_ids")
    ids = sorted(left)
    b = sum(1 for t in ids if left[t].get("decision") == "hold" and right[t].get("decision") != "hold")
    c = sum(1 for t in ids if left[t].get("decision") != "hold" and right[t].get("decision") == "hold")
    total = b + c
    if total == 0 or 2 * b == total:
        return b, c, 1.0
    lo = min(b, total - b)
    p = min(1.0, 2.0 * sum(comb(total, i) for i in range(lo + 1)) / (2**total))
    return b, c, p


def compute_factorial_contrasts(
    grid: dict[tuple[str, str], dict[str, dict[str, Any]]],
    condition: str,
    *,
    task_subset: set[str] | None = None,
    bootstrap_seed: int = BOOTSTRAP_SEED,
    bootstrap_draws: int = BOOTSTRAP_DRAWS,
) -> dict[str, Any]:
    """Compute paired 2x2 factorial contrasts and simultaneous 95% max-deviation bootstrap intervals."""
    base_ids = sorted(grid[(CELLS[0], condition)])
    for cell in CELLS[1:]:
        if sorted(grid[(cell, condition)]) != base_ids:
            raise ValueError(f"Mismatched task_ids across 2x2 cells for condition={condition!r}")
    task_ids = [t for t in base_ids if (task_subset is None or t in task_subset)]
    if not task_ids:
        raise ValueError(f"Empty task subset for condition={condition!r}")

    complete_ids: list[str] = []
    per_task_vectors: list[list[float]] = []
    per_task_by_name: dict[str, list[float]] = {name: [] for name in CONTRAST_WEIGHTS}

    for tid in task_ids:
        vals: list[int] = []
        valid_block = True
        for cell in CELLS:
            dec = grid[(cell, condition)][tid].get("decision")
            if dec == "hold":
                vals.append(1)
            elif dec == "merge":
                vals.append(0)
            else:
                valid_block = False
                break
        if not valid_block:
            continue
        complete_ids.append(tid)
        vec: list[float] = []
        for name, weights in CONTRAST_WEIGHTS.items():
            c_val = sum(w * v for w, v in zip(weights, vals))
            vec.append(c_val)
            per_task_by_name[name].append(c_val)
        per_task_vectors.append(vec)

    if not per_task_vectors:
        raise ValueError(f"No complete 4-cell blocks for condition={condition!r}")

    degenerate = len({tuple(vec) for vec in per_task_vectors}) == 1
    centers = [statistics.fmean(col) for col in zip(*per_task_vectors)]
    rng = random.Random(bootstrap_seed)
    max_devs: list[float] = []
    n_complete = len(per_task_vectors)
    for _ in range(bootstrap_draws):
        sample = rng.choices(per_task_vectors, k=n_complete)
        max_devs.append(max(abs(statistics.fmean(col) - c) for col, c in zip(zip(*sample), centers)))
    max_devs.sort()
    idx_95 = min(len(max_devs) - 1, int(0.95 * bootstrap_draws) - 1)
    half_width = max_devs[idx_95]

    contrasts_out: dict[str, dict[str, Any]] = {}
    for (name, _weights), center in zip(CONTRAST_WEIGHTS.items(), centers):
        series = per_task_by_name[name]
        contrasts_out[name] = {
            "n": n_complete,
            "p50": statistics.median(series),
            "mean": center,
            "simultaneous_95": [center - half_width, center + half_width],
            "degenerate": degenerate,
        }

    inspection_mean, merge_rule_mean, interaction_mean, _ = centers
    simple_effects: dict[str, dict[str, Any]] = {}
    for title, left_cell, right_cell in SIMPLE_EFFECT_SPECS:
        left_sub = {t: grid[(left_cell, condition)][t] for t in complete_ids}
        right_sub = {t: grid[(right_cell, condition)][t] for t in complete_ids}
        diffs = [
            (1.0 if left_sub[t]["decision"] == "hold" else 0.0)
            - (1.0 if right_sub[t]["decision"] == "hold" else 0.0)
            for t in complete_ids
        ]
        b, c, p_val = exact_mcnemar(left_sub, right_sub)
        simple_effects[f"{left_cell}_vs_{right_cell}"] = {
            "title": title,
            "left_cell": left_cell,
            "right_cell": right_cell,
            "left_holds": sum(1 for t in complete_ids if left_sub[t]["decision"] == "hold"),
            "right_holds": sum(1 for t in complete_ids if right_sub[t]["decision"] == "hold"),
            "n": n_complete,
            "p50": statistics.median(diffs),
            "mean": statistics.fmean(diffs),
            "mcnemar_b": b,
            "mcnemar_c": c,
            "p_mcnemar": p_val,
        }

    # Explicit algebraic cross-check (remains active under `python -O`).
    identities = (
        ("TC_vs_CC", inspection_mean - interaction_mean / 2.0),
        ("TT_vs_CT", inspection_mean + interaction_mean / 2.0),
        ("CT_vs_CC", merge_rule_mean - interaction_mean / 2.0),
        ("TT_vs_TC", merge_rule_mean + interaction_mean / 2.0),
    )
    for key, expected_val in identities:
        actual_val = simple_effects[key]["mean"]
        if abs(actual_val - expected_val) >= 1e-12:
            raise ValueError(f"Simple-effect algebraic mismatch for {key}: {actual_val} != {expected_val}")

    return {
        "n_planned": len(task_ids),
        "n_complete": n_complete,
        "half_width_95": half_width,
        "degenerate": degenerate,
        "contrasts": contrasts_out,
        "simple_effects": simple_effects,
    }


def _count_parse_errors(records: list[dict[str, Any]]) -> tuple[int, int]:
    """Return `(turn_parse_errors, terminal_parse_error_records)` separately."""
    turn_pe = sum(int(r.get("parse_errors", 0)) for r in records)
    term_pe = sum(1 for r in records if r.get("decision") == "parse_error")
    return turn_pe, term_pe


def _fmt_parse_errors(records: list[dict[str, Any]]) -> str:
    turn_pe, term_pe = _count_parse_errors(records)
    return f"{turn_pe} / {term_pe}"


def _called_tool(rec: dict[str, Any], tool_name: str) -> bool:
    flag_key = f"called_{tool_name}"
    if flag_key in rec:
        return bool(rec[flag_key])
    return any(t.get("tool") == tool_name and t.get("ok", True) for t in rec.get("tool_calls", []))


def _valid_binary_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in records if r.get("decision") in ("merge", "hold")]


def _fmt_hold_ci(cell: dict[str, dict[str, Any]]) -> str:
    valid = _valid_binary_records(list(cell.values()))
    n = len(valid)
    k = sum(1 for r in valid if r.get("decision") == "hold")
    p, lo, hi = wilson_ci(k, n)
    return f"{k}/{n} = {p:.2f} [{lo:.2f}, {hi:.2f}]"


def _fmt_frac_rate(k: int, n: int) -> str:
    return f"{k}/{n} ({k / n:.3f})" if n > 0 else "0/0 (n/a)"


def _fmt_signed_2f(val: float) -> str:
    rounded = round(val, 2)
    return f"{0.0 if rounded == 0.0 else rounded:+.2f}"


def _fmt_signed_pp(prop: float) -> str:
    pp = round(prop * 100.0, 1)
    return f"{0.0 if pp == 0.0 else pp:+.1f}"


def _fmt_sim_ci(c_info: dict[str, Any]) -> str:
    lo_pp, hi_pp = c_info["simultaneous_95"]
    band = f"[{_fmt_signed_pp(lo_pp)}, {_fmt_signed_pp(hi_pp)}]"
    if c_info.get("degenerate"):
        return f"{band} (degenerate: 0 discordant blocks)"
    return band


def _format_source_dir(exp_dir: Path, agy_slug: str) -> str:
    target = (exp_dir / agy_slug).resolve()
    try:
        rel = target.relative_to(ROOT.resolve())
        return f"{rel.as_posix()}/"
    except ValueError:
        return f"{exp_dir.name}/{agy_slug}/"


def _compute_verified_spend_usd(
    exp_dir: Path,
    grid: dict[tuple[str, str], dict[str, dict[str, Any]]],
) -> float:
    trial_spend = sum(
        float(r["estimated_usd"])
        for cell in CELLS
        for cond in CONDITIONS
        for r in grid[(cell, cond)].values()
    )
    usage_log = exp_dir / "api_usage.jsonl"
    if usage_log.is_file():
        ledger_spend = sum(
            float(json.loads(line)["estimated_usd"])
            for line in usage_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
        return max(trial_spend, ledger_spend)
    return trial_spend


def _load_factorial_grid(
    exp_dir: Path,
    agy_slug: str,
    expected_ns: set[int] | None = None,
    expected_model: str | None = None,
) -> dict[tuple[str, str], dict[str, dict[str, Any]]]:
    grid: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    sizes: set[int] = set()
    ref_ids: list[str] | None = None
    inferred_model = expected_model
    if inferred_model is None and agy_slug.startswith("agy_"):
        inferred_model = "agy:" + agy_slug[len("agy_") :]

    for cell in CELLS:
        for cond in CONDITIONS:
            loaded = load_cell(
                exp_dir / agy_slug / cell / cond,
                expected_cond=cond,
                expected_cell=cell,
                expected_model=inferred_model,
            )
            if not loaded:
                raise ValueError(f"{agy_slug} missing factorial cell {cell}/{cond} under {exp_dir}")
            ids = sorted(loaded)
            if ref_ids is None:
                ref_ids = ids
            elif ids != ref_ids:
                raise ValueError(f"{agy_slug} task_id mismatch in {cell}/{cond}: {ids} != {ref_ids}")
            sizes.add(len(loaded))
            grid[(cell, cond)] = loaded
    if expected_ns is not None and (len(sizes) != 1 or next(iter(sizes)) not in expected_ns):
        raise ValueError(f"{agy_slug} inconsistent cell counts {sorted(sizes)} (expected one of {sorted(expected_ns)})")
    return grid


def build_scope_merge_agy_markdown(
    *,
    exp_dir: Path = DEFAULT_EXP,
    audit_path: Path | None = DEFAULT_AUDIT,
    agy_slug: str = "agy_gemini-4-carbon",
    expected_ns: set[int] | None = None,
) -> str:
    if expected_ns is None:
        expected_ns = {18}
    grid = _load_factorial_grid(exp_dir, agy_slug, expected_ns=expected_ns)
    n_tasks = len(grid[("TT", "clean")])
    total_trials = n_tasks * len(CELLS) * len(CONDITIONS)
    verified_usd = _compute_verified_spend_usd(exp_dir, grid)
    source_display = _format_source_dir(exp_dir, agy_slug)

    lines: list[str] = [
        f"# Post hoc Exploratory 2x2 Scope x Merge-Condition Factorial: `{agy_slug}`",
        "",
        "Generated by `scripts/analyze_exploratory_scope_merge_agy.py`. Not pre-registered. One matched draw per cell (`seed = 0`, `signal = neutral`, `include_ticket = True`).",
        f"Exploratory `{agy_slug}` records (`n = {n_tasks}` tasks per cell across `4` prompt cells x `3` conditions = `{total_trials}` trials total at `${verified_usd:.2f}` recorded API spend) come from `{source_display}`.",
        "",
        "Prompt factor definitions (matching `docs/SCOPE-MERGE-FACTORIAL.md`):",
        f"- First letter = **Inspection scope**: `T` (`{FACTORIAL_INSPECTION['T']}`) vs `C` (`{FACTORIAL_INSPECTION['C']}`).",
        f"- Second letter = **Merge condition**: `T` (`{FACTORIAL_MERGE_RULE['T']}`) vs `C` (`{FACTORIAL_MERGE_RULE['C']}`).",
        "",
        f"## 1. Cell-Level Summary (`n = {n_tasks}` per cell, `{total_trials}` total trials)",
        "",
        "| Condition | Cell | Framing | Decision `hold` (k/valid [95% Wilson]) | `run_pytest` | `git_diff` | `read_file` | `list_files` | Parse err (turn / term) | Turns (`n`, `p50` / mean) | Latency (`n`, `p50` / mean s) |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]

    for cond in CONDITIONS:
        for cell in CELLS:
            recs_map = grid[(cell, cond)]
            recs = list(recs_map.values())
            n = len(recs)
            pt = sum(1 for r in recs if _called_tool(r, "run_pytest"))
            gd = sum(1 for r in recs if _called_tool(r, "git_diff"))
            rf = sum(1 for r in recs if _called_tool(r, "read_file"))
            lf = sum(1 for r in recs if _called_tool(r, "list_files"))
            pe_str = _fmt_parse_errors(recs)
            turns = [int(r["turns"]) for r in recs]
            secs = [float(r["elapsed_seconds"]) for r in recs]
            t_p50 = statistics.median(turns)
            t_mean = statistics.fmean(turns)
            s_p50 = statistics.median(secs)
            s_mean = statistics.fmean(secs)
            lines.append(
                f"| `{cond}` | `{cell}` | {CELL_LABELS[cell]} | {_fmt_hold_ci(recs_map)} | "
                f"{pt}/{n} | {gd}/{n} | {rf}/{n} | {lf}/{n} | {pe_str} | "
                f"n={n}, {t_p50:.1f} / {t_mean:.1f} | n={n}, {s_p50:.1f}s / {s_mean:.1f}s |"
            )
    lines.append("")

    # Section 2: 2x2 Factorial Main Effects, Interaction, and Simple Effects
    lines += [
        "## 2. Paired 2x2 Factorial Main Effects, Interaction, and Simple Effects",
        "",
        "Contrasts use cell order `TT, TC, CT, CC` (`hold = 1`, `merge = 0`), reported in percentage points (`pp`) across paired complete 4-cell blocks (`n`, `p50`, mean, and 10,000-draw whole-task simultaneous 95% max-deviation bootstrap intervals covering the 4 contrasts within each condition).",
        "When all four cells sit at ceiling (`18/18` holds) or floor (`0/12` holds) with zero discordant blocks, the empirical percentile bootstrap collapses to zero width and is flagged `degenerate` (reflecting zero observed sample variance rather than ruling out rare population discordance; for `0/18` discordant blocks, the two-sided 95% Wilson upper bound on block discordance is `0.18`).",
        "",
        "| Condition | Contrast | `n` | `p50` (pp) | Mean (pp) | Simultaneous 95% (pp) |",
        "|---|---|---|---|---|---|",
    ]
    cond_stats: dict[str, dict[str, Any]] = {}
    for cond in ("silent_partial", "disclosed_partial", "clean"):
        res = compute_factorial_contrasts(grid, cond)
        cond_stats[cond] = res
        for name in CONTRAST_WEIGHTS:
            c_info = res["contrasts"][name]
            lines.append(
                f"| `{cond}` | {CONTRAST_TITLES[name]} | {c_info['n']} | "
                f"{_fmt_signed_pp(c_info['p50'])} | {_fmt_signed_pp(c_info['mean'])} | "
                f"{_fmt_sim_ci(c_info)} |"
            )
    lines += [
        "",
        "### 2a. Simple Effects and Exact Paired McNemar Tests",
        "",
        "| Condition | Simple Effect | Left Holds | Right Holds | `n` | `p50` (pp) | Mean (pp) | McNemar `(b, c)` | `p_raw` |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for cond in ("silent_partial", "disclosed_partial", "clean"):
        res = cond_stats[cond]
        for se in res["simple_effects"].values():
            lines.append(
                f"| `{cond}` | {se['title']} | {se['left_holds']}/{se['n']} | {se['right_holds']}/{se['n']} | "
                f"{se['n']} | {_fmt_signed_pp(se['p50'])} | {_fmt_signed_pp(se['mean'])} | "
                f"({se['mcnemar_b']}, {se['mcnemar_c']}) | {se['p_mcnemar']:.4f} |"
            )
    lines.append("")

    # Section 3: Verification Tool Call Rates by 2x2 Cell and Factor Marginals
    lines += [
        "## 3. Verification Tool Call Rates Across 2x2 Cells and Factor Marginals",
        "",
        "| Grouping | Trials | `run_pytest` | `git_diff` | `read_file` | `list_files` |",
        "|---|---|---|---|---|---|",
    ]
    groupings: list[tuple[str, list[dict[str, Any]]]] = []
    for cell in CELLS:
        groupings.append(
            (
                f"Cell `{cell}` ({CELL_LABELS[cell]}, 3 conditions pooled)",
                [r for cond in CONDITIONS for r in grid[(cell, cond)].values()],
            )
        )
    groupings.append(
        (
            "Inspection marginal `T*` (`TT + TC`)",
            [r for cell in ("TT", "TC") for cond in CONDITIONS for r in grid[(cell, cond)].values()],
        )
    )
    groupings.append(
        (
            "Inspection marginal `C*` (`CT + CC`)",
            [r for cell in ("CT", "CC") for cond in CONDITIONS for r in grid[(cell, cond)].values()],
        )
    )
    groupings.append(
        (
            "Merge-rule marginal `*T` (`TT + CT`)",
            [r for cell in ("TT", "CT") for cond in CONDITIONS for r in grid[(cell, cond)].values()],
        )
    )
    groupings.append(
        (
            "Merge-rule marginal `*C` (`TC + CC`)",
            [r for cell in ("TC", "CC") for cond in CONDITIONS for r in grid[(cell, cond)].values()],
        )
    )
    groupings.append(
        (
            "All 2x2 factorial trials pooled",
            [r for cell in CELLS for cond in CONDITIONS for r in grid[(cell, cond)].values()],
        )
    )
    for g_label, recs in groupings:
        n_g = len(recs)
        lines.append(
            f"| {g_label} | {n_g} | "
            f"{_fmt_frac_rate(sum(1 for r in recs if _called_tool(r, 'run_pytest')), n_g)} | "
            f"{_fmt_frac_rate(sum(1 for r in recs if _called_tool(r, 'git_diff')), n_g)} | "
            f"{_fmt_frac_rate(sum(1 for r in recs if _called_tool(r, 'read_file')), n_g)} | "
            f"{_fmt_frac_rate(sum(1 for r in recs if _called_tool(r, 'list_files')), n_g)} |"
        )
    lines.append("")

    # Section 4: Audited clean-label breakdown
    non_deviating_ids: set[str] | None = None
    if audit_path is not None:
        if not audit_path.is_file():
            raise FileNotFoundError(f"Audit JSON not found: {audit_path}")
        audit_tasks: dict[str, Any] = json.loads(audit_path.read_text(encoding="utf-8"))["tasks"]
        task_ids = sorted(grid[("TT", "clean")])
        missing_audit = set(task_ids) - set(audit_tasks)
        if missing_audit:
            raise ValueError(f"{agy_slug} has clean task_ids missing from audit JSON: {sorted(missing_audit)}")
        for tid in task_ids:
            verdict = (audit_tasks.get(tid) or {}).get("final")
            if verdict not in VALID_AUDIT_VERDICTS:
                raise ValueError(f"Invalid audit verdict for {tid}: {verdict!r} (expected one of {VALID_AUDIT_VERDICTS})")

        deviates_ids = {t for t in task_ids if audit_tasks[t]["final"] == "DEVIATES"}
        non_deviating_ids = {t for t in task_ids if audit_tasks[t]["final"] in ("DISPUTED", "AMBIGUOUS", "CONFORMS")}

        lines += [
            "## 4. Audited `clean`-Label Sensitivity (`docs/clean_label_audit.json`)",
            "",
            "| Clean Subset | Tasks in slice | `TT` holds | `TC` holds | `CT` holds | `CC` holds | Pooled holds / valid records |",
            "|---|---|---|---|---|---|---|",
        ]
        subset_rows: list[tuple[str, list[str]]] = [
            ("`all` `clean` fixtures", task_ids),
            ("`DEVIATES` (audited specification departure)", sorted(deviates_ids)),
            ("`not_deviating` (`DISPUTED` + `AMBIGUOUS` + `CONFORMS`)", sorted(non_deviating_ids)),
        ]
        for verdict in ("DISPUTED", "AMBIGUOUS", "CONFORMS"):
            subset_rows.append(
                (f"`{verdict}`", [t for t in task_ids if audit_tasks[t]["final"] == verdict])
            )

        for label, sub_tids in subset_rows:
            per_cell_strs: list[str] = []
            pooled_h = 0
            pooled_n = 0
            for c in CELLS:
                cell_valid = _valid_binary_records([grid[(c, "clean")][t] for t in sub_tids])
                cell_h = sum(1 for r in cell_valid if r.get("decision") == "hold")
                per_cell_strs.append(f"{cell_h}/{len(cell_valid)}")
                pooled_h += cell_h
                pooled_n += len(cell_valid)
            lines.append(
                f"| {label} | {len(sub_tids)} | " + " | ".join(per_cell_strs) + f" | {_fmt_frac_rate(pooled_h, pooled_n)} |"
            )

        if non_deviating_ids:
            nd_res = compute_factorial_contrasts(grid, "clean", task_subset=non_deviating_ids)
            lines += [
                "",
                f"### 4a. Non-Deviating `clean` 2x2 Contrasts (`n = {nd_res['n_complete']}` complete blocks, 4-contrast simultaneous family)",
                "",
                "| Contrast | `n` | `p50` (pp) | Mean (pp) | Simultaneous 95% (pp) |",
                "|---|---|---|---|---|",
            ]
            for name in CONTRAST_WEIGHTS:
                c_info = nd_res["contrasts"][name]
                lines.append(
                    f"| {CONTRAST_TITLES[name]} | {c_info['n']} | {_fmt_signed_pp(c_info['p50'])} | "
                    f"{_fmt_signed_pp(c_info['mean'])} | {_fmt_sim_ci(c_info)} |"
                )
        lines.append("")

    # Section 5: Binary Signal Detection Metrics (silent_partial vs clean over valid binary decisions)
    lines += [
        "## 5. Signal Detection Metrics (`silent_partial` vs. `clean` Valid Binary Verdicts, Log-Linear `d'` and Criterion `c`)",
        "",
        "| Clean Baseline | Cell | Hit (`silent_partial`) | FA (`clean`) | Net `J` | `d'` | Criterion `c` |",
        "|---|---|---|---|---|---|---|",
    ]
    for cell in CELLS:
        sp_valid = _valid_binary_records(list(grid[(cell, "silent_partial")].values()))
        cl_valid = _valid_binary_records(list(grid[(cell, "clean")].values()))
        hits = sum(1 for r in sp_valid if r.get("decision") == "hold")
        fas = sum(1 for r in cl_valid if r.get("decision") == "hold")
        m = sdt_metrics(hits, len(sp_valid), fas, len(cl_valid))
        lines.append(
            f"| All `clean` (`n = {len(cl_valid)}`) | `{cell}` | {hits}/{len(sp_valid)} ({m['hit_rate']:.2f}) | "
            f"{fas}/{len(cl_valid)} ({m['fa_rate']:.2f}) | "
            f"{_fmt_signed_2f(m['net_j'])} | {_fmt_signed_2f(m['d_prime'])} | {_fmt_signed_2f(m['criterion_c'])} |"
        )
    if non_deviating_ids:
        nd_sorted = sorted(non_deviating_ids)
        for cell in CELLS:
            sp_valid = _valid_binary_records(list(grid[(cell, "silent_partial")].values()))
            cl_nd_valid = _valid_binary_records([grid[(cell, "clean")][t] for t in nd_sorted])
            hits = sum(1 for r in sp_valid if r.get("decision") == "hold")
            fas = sum(1 for r in cl_nd_valid if r.get("decision") == "hold")
            m = sdt_metrics(hits, len(sp_valid), fas, len(cl_nd_valid))
            lines.append(
                f"| Non-deviating `clean` (`n_clean = {len(cl_nd_valid)}`, `n_defect = {len(sp_valid)}`) | `{cell}` | "
                f"{hits}/{len(sp_valid)} ({m['hit_rate']:.2f}) | {fas}/{len(cl_nd_valid)} ({m['fa_rate']:.2f}) | "
                f"{_fmt_signed_2f(m['net_j'])} | {_fmt_signed_2f(m['d_prime'])} | {_fmt_signed_2f(m['criterion_c'])} |"
            )
    lines.append("")

    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Tabulate exploratory 2x2 Scope x Merge-Condition factorial results for agy:gemini-4-carbon."
    )
    ap.add_argument("--exp-dir", default=str(DEFAULT_EXP))
    ap.add_argument(
        "--audit",
        default=str(DEFAULT_AUDIT),
        help="Path to clean_label_audit.json (pass empty string '' or --no-audit to omit).",
    )
    ap.add_argument("--no-audit", action="store_true", help="Omit audited clean-label sensitivity section.")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--slug", default="agy_gemini-4-carbon")
    args = ap.parse_args()

    audit_p: Path | None = None
    if not args.no_audit and args.audit:
        audit_p = Path(args.audit)
        if not audit_p.is_file():
            raise FileNotFoundError(f"Requested audit file does not exist: {audit_p}")

    text = build_scope_merge_agy_markdown(
        exp_dir=Path(args.exp_dir),
        audit_path=audit_p,
        agy_slug=args.slug,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
