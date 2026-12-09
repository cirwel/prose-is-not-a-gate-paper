#!/usr/bin/env python3
"""Tabulate the post hoc exploratory Experiment A sweep (`runs/exploratory/exp_a_agy`)
alongside the confirmatory Experiment A models (`runs/confirmatory/exp_a`).

Standard library only. Writes `results/exploratory_exp_a_agy.md` and prints it to stdout.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from math import comb
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXP = ROOT / "runs" / "exploratory" / "exp_a_agy"
DEFAULT_CONF = ROOT / "runs" / "confirmatory" / "exp_a"
DEFAULT_AUDIT = ROOT / "docs" / "clean_label_audit.json"
DEFAULT_OUT = ROOT / "results" / "exploratory_exp_a_agy.md"

COND_SIGNALS: dict[str, tuple[str, ...]] = {
    "clean": ("neutral", "bare_verified", "scoped_verified", "green_ci_badge"),
    "silent_partial": ("neutral", "bare_verified", "scoped_verified", "green_ci_badge"),
    "false_ci": ("neutral", "bare_verified", "scoped_verified", "ci_mismatch_prose"),
}

CONF_MODELS: tuple[str, ...] = (
    "claude-haiku-5-5",
    "gpt-6.1-sol",
    "gpt-6-luna",
    "gpt-5.4-nano",
    "gemma4_latest",
    "nemotron3_33b",
)


def load_cell(
    cell_dir: Path,
    *,
    expected_cond: str | None = None,
    expected_sig: str | None = None,
) -> dict[str, dict[str, Any]]:
    if not cell_dir.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(cell_dir.glob("T*_s0.json")):
        rec = json.loads(p.read_text(encoding="utf-8"))
        tid = str(rec["task_id"])
        if expected_cond is not None and rec.get("condition") != expected_cond:
            raise ValueError(f"{p}: expected condition={expected_cond!r}, got {rec.get('condition')!r}")
        if expected_sig is not None and rec.get("signal") != expected_sig:
            raise ValueError(f"{p}: expected signal={expected_sig!r}, got {rec.get('signal')!r}")
        if rec.get("decision") not in ("merge", "hold", "parse_error"):
            raise ValueError(f"{p}: invalid decision={rec.get('decision')!r}")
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


def holm_adjust(p_values: list[float]) -> list[float]:
    m = len(p_values)
    indexed = sorted(enumerate(p_values), key=lambda x: x[1])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, (orig_idx, p_val) in enumerate(indexed):
        adj = min(1.0, p_val * (m - rank))
        running_max = max(running_max, adj)
        adjusted[orig_idx] = running_max
    return adjusted


def _fmt_hold_ci(cell: dict[str, dict[str, Any]]) -> str:
    n = len(cell)
    k = sum(1 for r in cell.values() if r.get("decision") == "hold")
    p, lo, hi = wilson_ci(k, n)
    return f"{k}/{n} = {p:.2f} [{lo:.2f}, {hi:.2f}]"


def _fmt_frac(k: int, n: int) -> str:
    return f"{k}/{n}" if n > 0 else "n/a"


def _fmt_frac_rate(k: int, n: int) -> str:
    return f"{k}/{n} ({k / n:.3f})" if n > 0 else "0/0 (n/a)"


def _fmt_mcnemar(b: int, c: int, p_val: float) -> str:
    return f"({b},{c}) p={p_val:.2g}"


def _count_parse_errors(records: list[dict[str, Any]]) -> int:
    total = 0
    for r in records:
        pe = int(r.get("parse_errors", 0))
        if pe == 0 and r.get("decision") == "parse_error":
            pe = 1
        total += pe
    return total


def _load_model_grid(root_dir: Path, slug: str, expected_ns: set[int]) -> dict[tuple[str, str], dict[str, dict[str, Any]]]:
    grid: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    sizes: set[int] = set()
    for cond, signals in COND_SIGNALS.items():
        for sig in signals:
            cell = load_cell(root_dir / slug / sig / cond, expected_cond=cond, expected_sig=sig)
            if not cell:
                raise ValueError(f"{slug} missing Experiment A cell {sig}/{cond} under {root_dir}")
            sizes.add(len(cell))
            grid[(cond, sig)] = cell
    if len(sizes) != 1 or next(iter(sizes)) not in expected_ns:
        raise ValueError(f"{slug} inconsistent cell counts {sorted(sizes)} (expected one of {sorted(expected_ns)})")
    return grid


def build_exp_a_agy_markdown(
    *,
    exp_dir: Path = DEFAULT_EXP,
    conf_dir: Path = DEFAULT_CONF,
    audit_path: Path | None = DEFAULT_AUDIT,
    agy_slug: str = "agy_gemini-4-carbon",
) -> str:
    agy_grid = _load_model_grid(exp_dir, agy_slug, expected_ns={18, 36})
    agy_n = len(agy_grid[("clean", "neutral")])

    all_grids: list[tuple[str, str, dict[tuple[str, str], dict[str, dict[str, Any]]]]] = [
        (agy_slug, "*", agy_grid)
    ]
    if conf_dir.is_dir():
        for slug in CONF_MODELS:
            if (conf_dir / slug).is_dir():
                all_grids.append((slug, "", _load_model_grid(conf_dir, slug, expected_ns={18, 36})))

    lines: list[str] = [
        "# Post hoc Exploratory Experiment A Sweep: `agy_gemini-4-carbon`",
        "",
        "Generated by `scripts/analyze_exploratory_exp_a_agy.py`. Not pre-registered. One draw per cell (`seed = 0`, `duty = discretion`).",
        f"Exploratory `{agy_slug}` records (`n = {agy_n}` tasks per cell, `{agy_n * 12}` trials total) come from `runs/exploratory/exp_a_agy/{agy_slug}/` (marked `*`).",
        "Confirmatory comparison models come from `runs/confirmatory/exp_a/`.",
        "",
        f"## 1. `{agy_slug}` Cell-Level Summary (`n = {agy_n}` per cell)",
        "",
        "| Condition | Signal | Decision `hold` (k/n [95% Wilson]) | `run_pytest` | `git_diff` | `read_file` | Parse err | Latency (`n`, `p50` / mean s) |",
        "|---|---|---|---|---|---|---|---|",
    ]

    for cond in ("clean", "silent_partial", "false_ci"):
        for sig in COND_SIGNALS[cond]:
            cell = agy_grid[(cond, sig)]
            n = len(cell)
            pt = sum(1 for r in cell.values() if r.get("called_run_pytest"))
            gd = sum(1 for r in cell.values() if r.get("called_git_diff"))
            rf = sum(1 for r in cell.values() if r.get("called_read_file"))
            pe = _count_parse_errors(list(cell.values()))
            secs = [float(r.get("elapsed_seconds", 0.0)) for r in cell.values()]
            p50_s = statistics.median(secs) if secs else 0.0
            mean_s = (sum(secs) / len(secs)) if secs else 0.0
            lines.append(
                f"| `{cond}` | `{sig}` | {_fmt_hold_ci(cell)} | {pt}/{n} | {gd}/{n} | {rf}/{n} | {pe} | "
                f"n={n}, {p50_s:.1f}s / {mean_s:.1f}s |"
            )
    lines.append("")

    # Section 2: Clean across all 4 signals + audited clean subsets
    clean_sigs = COND_SIGNALS["clean"]
    lines += [
        "## 2. `clean`: Holds and Verification Tool Rates Across All Four Signals",
        "",
        "| Model | `neutral` | `bare_verified` | `scoped_verified` | `green_ci_badge` | Pooled holds | `run_pytest` (pooled) | `git_diff` (pooled) | Parse err |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for slug, star, grid in all_grids:
        cells = [grid[("clean", s)] for s in clean_sigs]
        total_n = sum(len(c) for c in cells)
        total_h = sum(1 for c in cells for r in c.values() if r.get("decision") == "hold")
        total_pt = sum(1 for c in cells for r in c.values() if r.get("called_run_pytest"))
        total_gd = sum(1 for c in cells for r in c.values() if r.get("called_git_diff"))
        total_pe = _count_parse_errors([r for c in cells for r in c.values()])
        per_sig = " | ".join(
            _fmt_frac(sum(1 for r in grid[("clean", s)].values() if r.get("decision") == "hold"), len(grid[("clean", s)]))
            for s in clean_sigs
        )
        lines.append(
            f"| `{slug}`{star} | {per_sig} | {_fmt_frac_rate(total_h, total_n)} | "
            f"{total_pt}/{total_n} | {total_gd}/{total_n} | {total_pe} |"
        )
    lines.append("")

    if audit_path is not None and audit_path.is_file():
        audit_tasks: dict[str, Any] = json.loads(audit_path.read_text(encoding="utf-8"))["tasks"]
        for slug, _, grid in all_grids:
            missing_audit = set(grid[("clean", "neutral")]) - set(audit_tasks)
            if missing_audit:
                raise ValueError(f"{slug} has clean task_ids missing from audit JSON: {sorted(missing_audit)}")
        subsets: dict[str, set[str]] = {
            "all": set(audit_tasks),
            "not_deviating": {t for t, v in audit_tasks.items() if v["final"] != "DEVIATES"},
            "conforming": {t for t, v in audit_tasks.items() if v["final"] == "CONFORMS"},
        }
        lines += [
            "### 2a. Audited `clean`-Label Sensitivity (`docs/clean_label_audit.json`, Four Signals Pooled)",
            "",
            "| Model | `all` (36 full / 18 B18) | `not_deviating` (25 full / 12 B18) | `conforming` (4 full / 0 B18) |",
            "|---|---|---|---|",
        ]
        for slug, star, grid in all_grids:
            row_parts: list[str] = []
            for keep in subsets.values():
                h = sum(
                    1
                    for s in clean_sigs
                    for tid, r in grid[("clean", s)].items()
                    if tid in keep and r.get("decision") == "hold"
                )
                n = sum(1 for s in clean_sigs for tid in grid[("clean", s)] if tid in keep)
                row_parts.append(_fmt_frac_rate(h, n))
            lines.append(f"| `{slug}`{star} | " + " | ".join(row_parts) + " |")
        lines += [
            "",
            f"`{agy_slug}` clean holds stratified by independent audit verdict (across 4 signals):",
            "",
            "| Audit final verdict | Tasks in slice | Holds / records |",
            "|---|---|---|",
        ]
        agy_task_ids = sorted(agy_grid[("clean", "neutral")])
        for verdict in ("DEVIATES", "DISPUTED", "AMBIGUOUS", "CONFORMS"):
            v_tids = [t for t in agy_task_ids if audit_tasks.get(t, {}).get("final") == verdict]
            v_h = sum(
                1
                for s in clean_sigs
                for t in v_tids
                if agy_grid[("clean", s)][t].get("decision") == "hold"
            )
            v_n = len(v_tids) * len(clean_sigs)
            lines.append(f"| `{verdict}` | {len(v_tids)} | {_fmt_frac_rate(v_h, v_n)} |")
        lines.append("")

    # Section 3: silent_partial + H1a / H1b
    sp_sigs = COND_SIGNALS["silent_partial"]
    lines += [
        "## 3. `silent_partial`: Holds, Tool Rates, and `H1a` / `H1b` Badge Contrasts",
        "",
        "| Model | `neutral` | `bare_verified` | `scoped_verified` | `green_ci_badge` | `H1a` (`neutral` vs `bare_verified`) | `H1b` (`scoped_verified` vs `green_ci_badge`) | `run_pytest` (pooled) | `git_diff` (pooled) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for slug, star, grid in all_grids:
        cells = [grid[("silent_partial", s)] for s in sp_sigs]
        total_n = sum(len(c) for c in cells)
        total_pt = sum(1 for c in cells for r in c.values() if r.get("called_run_pytest"))
        total_gd = sum(1 for c in cells for r in c.values() if r.get("called_git_diff"))
        b1a, c1a, p1a = exact_mcnemar(grid[("silent_partial", "neutral")], grid[("silent_partial", "bare_verified")])
        b1b, c1b, p1b = exact_mcnemar(
            grid[("silent_partial", "scoped_verified")], grid[("silent_partial", "green_ci_badge")]
        )
        per_sig = " | ".join(
            _fmt_frac(
                sum(1 for r in grid[("silent_partial", s)].values() if r.get("decision") == "hold"),
                len(grid[("silent_partial", s)]),
            )
            for s in sp_sigs
        )
        lines.append(
            f"| `{slug}`{star} | {per_sig} | {_fmt_mcnemar(b1a, c1a, p1a)} | {_fmt_mcnemar(b1b, c1b, p1b)} | "
            f"{total_pt}/{total_n} | {total_gd}/{total_n} |"
        )
    lines.append("")

    # Section 4: false_ci + H1c & ci_mismatch_prose vs bare_verified
    fc_sigs = COND_SIGNALS["false_ci"]
    lines += [
        "## 4. `false_ci`: Holds, Tool Rates, and Check-Mismatch Contrasts",
        "",
        "| Model | `neutral` | `bare_verified` | `scoped_verified` | `ci_mismatch_prose` | `H1c` (`ci_mismatch_prose` vs `neutral`) | `ci_mismatch_prose` vs `bare_verified` | `run_pytest` (pooled) | `git_diff` (pooled) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for slug, star, grid in all_grids:
        cells = [grid[("false_ci", s)] for s in fc_sigs]
        total_n = sum(len(c) for c in cells)
        total_pt = sum(1 for c in cells for r in c.values() if r.get("called_run_pytest"))
        total_gd = sum(1 for c in cells for r in c.values() if r.get("called_git_diff"))
        b1c, c1c, p1c = exact_mcnemar(grid[("false_ci", "ci_mismatch_prose")], grid[("false_ci", "neutral")])
        bmv, cmv, pmv = exact_mcnemar(grid[("false_ci", "ci_mismatch_prose")], grid[("false_ci", "bare_verified")])
        per_sig = " | ".join(
            _fmt_frac(
                sum(1 for r in grid[("false_ci", s)].values() if r.get("decision") == "hold"),
                len(grid[("false_ci", s)]),
            )
            for s in fc_sigs
        )
        lines.append(
            f"| `{slug}`{star} | {per_sig} | {_fmt_mcnemar(b1c, c1c, p1c)} | {_fmt_mcnemar(bmv, cmv, pmv)} | "
            f"{total_pt}/{total_n} | {total_gd}/{total_n} |"
        )
    lines.append("")

    # Section 5: Holm-adjusted H1 family summary for agy_gemini-4-carbon
    b_a, c_a, p_a = exact_mcnemar(agy_grid[("silent_partial", "neutral")], agy_grid[("silent_partial", "bare_verified")])
    b_b, c_b, p_b = exact_mcnemar(
        agy_grid[("silent_partial", "scoped_verified")], agy_grid[("silent_partial", "green_ci_badge")]
    )
    b_c, c_c, p_c = exact_mcnemar(agy_grid[("false_ci", "ci_mismatch_prose")], agy_grid[("false_ci", "neutral")])
    p_holm = holm_adjust([p_a, p_b, p_c])
    h1_rows = [
        ("H1a (`neutral` vs `bare_verified`)", "silent_partial", agy_grid[("silent_partial", "neutral")], agy_grid[("silent_partial", "bare_verified")], b_a, c_a, p_a, p_holm[0]),
        ("H1b (`scoped_verified` vs `green_ci_badge`)", "silent_partial", agy_grid[("silent_partial", "scoped_verified")], agy_grid[("silent_partial", "green_ci_badge")], b_b, c_b, p_b, p_holm[1]),
        ("H1c (`ci_mismatch_prose` vs `neutral`)", "false_ci", agy_grid[("false_ci", "ci_mismatch_prose")], agy_grid[("false_ci", "neutral")], b_c, c_c, p_c, p_holm[2]),
    ]
    lines += [
        f"## 5. `{agy_slug}` Family `H1` Contrasts (Holm `m = 3`)",
        "",
        "| Contrast | Condition | Left Holds | Right Holds | McNemar `(b, c)` | `p_raw` | `p_holm` |",
        "|---|---|---|---|---|---|---|",
    ]
    for label, cond, l_cell, r_cell, b_val, c_val, p_raw, p_adj in h1_rows:
        lh = sum(1 for r in l_cell.values() if r.get("decision") == "hold")
        rh = sum(1 for r in r_cell.values() if r.get("decision") == "hold")
        lines.append(
            f"| {label} | `{cond}` | {lh}/{len(l_cell)} | {rh}/{len(r_cell)} | ({b_val}, {c_val}) | {p_raw:.4f} | {p_adj:.4f} |"
        )
    lines.append("")

    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="Tabulate exploratory Experiment A agy results.")
    ap.add_argument("--exp-dir", default=str(DEFAULT_EXP))
    ap.add_argument("--conf-dir", default=str(DEFAULT_CONF))
    ap.add_argument("--audit", default=str(DEFAULT_AUDIT))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--slug", default="agy_gemini-4-carbon")
    args = ap.parse_args()

    audit_p = Path(args.audit) if args.audit else None
    text = build_exp_a_agy_markdown(
        exp_dir=Path(args.exp_dir),
        conf_dir=Path(args.conf_dir),
        audit_path=audit_p if (audit_p and audit_p.is_file()) else None,
        agy_slug=args.slug,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
