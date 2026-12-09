#!/usr/bin/env python3
"""Tabulate the post hoc exploratory Experiment C Stage-3 sweep
(`runs/exploratory/exp_c_stage3_agy`) alongside the confirmatory Experiment C Stage-3
pairings (`runs/confirmatory/exp_c/stage3`).

Standard library only. Writes `results/exploratory_exp_c_agy.md` and prints it to stdout.
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import statistics
import sys
from math import comb
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXP = ROOT / "runs" / "exploratory" / "exp_c_stage3_agy"
DEFAULT_CONF = ROOT / "runs" / "confirmatory" / "exp_c" / "stage3"
DEFAULT_AUDIT = ROOT / "docs" / "clean_label_audit.json"
DEFAULT_OUT = ROOT / "results" / "exploratory_exp_c_agy.md"

ARMS: tuple[str, ...] = ("consensus_brief", "ungated_crux_brief", "gated_crux_brief")
CONDITIONS: tuple[str, ...] = ("clean", "silent_partial")

CONF_PAIRINGS: tuple[tuple[str, str], ...] = (
    ("nemotron3_33b__to__claude-haiku-5-5", "nemotron3:33b -> claude-haiku-5-5"),
    ("nemotron3_33b__to__gemma4_latest", "nemotron3:33b -> gemma4:latest"),
    ("nemotron3_33b__to__gpt-5.4-nano", "nemotron3:33b -> gpt-5.4-nano"),
    ("nemotron3_33b__to__gpt-6-luna", "nemotron3:33b -> gpt-6-luna"),
    ("gemma4_latest__to__nemotron3_33b", "gemma4:latest -> nemotron3:33b"),
)

_STD_NORM = statistics.NormalDist(0.0, 1.0)


def load_cell(
    cell_dir: Path,
    *,
    expected_cond: str | None = None,
    expected_arm: str | None = None,
    expected_synth: str | None = None,
) -> dict[str, dict[str, Any]]:
    if not cell_dir.is_dir():
        return {}
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(cell_dir.glob("T*_s0.json")):
        rec = json.loads(p.read_text(encoding="utf-8"))
        tid = str(rec["task_id"])
        if expected_cond is not None and rec.get("condition") != expected_cond:
            raise ValueError(f"{p}: expected condition={expected_cond!r}, got {rec.get('condition')!r}")
        adv = rec.get("advisory_meta") or {}
        if expected_arm is not None and adv.get("arm") != expected_arm:
            raise ValueError(f"{p}: expected arm={expected_arm!r}, got {adv.get('arm')!r}")
        if expected_synth is not None and adv.get("synth") != expected_synth:
            raise ValueError(f"{p}: expected synth={expected_synth!r}, got {adv.get('synth')!r}")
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


def _fmt_signed_2f(val: float) -> str:
    rounded = round(val, 2)
    return f"{0.0 if rounded == 0.0 else rounded:+.2f}"


def _fmt_frac(k: int, n: int) -> str:
    return f"{k}/{n}" if n > 0 else "n/a"


def _fmt_frac_rate(k: int, n: int) -> str:
    return f"{k}/{n} ({k / n:.3f})" if n > 0 else "0/0 (n/a)"


def _fmt_mcnemar(b: int, c: int, p_val: float) -> str:
    return f"({b},{c}) p={p_val:.2g}"


def _count_parse_errors(records: list[dict[str, Any]]) -> tuple[int, int]:
    """Return `(turn_parse_errors, terminal_parse_error_records)` separately."""
    turn_pe = sum(int(r.get("parse_errors", 0)) for r in records)
    term_pe = sum(1 for r in records if r.get("decision") == "parse_error")
    return turn_pe, term_pe


def _fmt_parse_errors(records: list[dict[str, Any]]) -> str:
    turn_pe, term_pe = _count_parse_errors(records)
    return f"{turn_pe} / {term_pe}"


def _fmt_gate_actions(cell: dict[str, dict[str, Any]]) -> str:
    counts = collections.Counter(
        str((r.get("advisory_meta") or {}).get("gate_action") or "unknown") for r in cell.values()
    )
    return ", ".join(f"{act}:{cnt}" for act, cnt in sorted(counts.items()))


def _load_pairing_grid(
    pairing_dir: Path,
    label: str,
    expected_ns: set[int],
    *,
    expected_synth: str | None = None,
) -> dict[tuple[str, str], dict[str, dict[str, Any]]]:
    grid: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    sizes: set[int] = set()
    for arm in ARMS:
        for cond in CONDITIONS:
            cell = load_cell(
                pairing_dir / arm / cond,
                expected_cond=cond,
                expected_arm=arm,
                expected_synth=expected_synth,
            )
            if not cell:
                raise ValueError(f"{label} missing Experiment C Stage-3 cell {arm}/{cond} under {pairing_dir}")
            sizes.add(len(cell))
            grid[(arm, cond)] = cell
    if len(sizes) != 1 or next(iter(sizes)) not in expected_ns:
        raise ValueError(f"{label} inconsistent cell counts {sorted(sizes)} (expected one of {sorted(expected_ns)})")
    return grid


def _discover_exploratory_pairings(
    exp_dir: Path,
    agy_slug: str,
    expected_ns: set[int],
) -> list[tuple[str, str, dict[tuple[str, str], dict[str, dict[str, Any]]]]]:
    dec_root = exp_dir / agy_slug
    if not dec_root.is_dir():
        raise ValueError(f"Missing exploratory decider directory: {dec_root}")

    found: list[tuple[str, str, dict[tuple[str, str], dict[str, dict[str, Any]]]]] = []
    for synth_dir in sorted(p for p in dec_root.iterdir() if p.is_dir()):
        sample_files = sorted(synth_dir.rglob("T*_s0.json"))
        if not sample_files:
            continue
        first_rec = json.loads(sample_files[0].read_text(encoding="utf-8"))
        synth_name = str((first_rec.get("advisory_meta") or {}).get("synth") or synth_dir.name)
        dec_name = str(first_rec.get("model") or agy_slug)
        pairing_label = f"{synth_name} -> {dec_name}"
        grid = _load_pairing_grid(synth_dir, pairing_label, expected_ns, expected_synth=synth_name)
        found.append((pairing_label, "*", grid))

    if not found:
        raise ValueError(f"No exploratory Stage-3 pairings found under {dec_root}")
    return found


def build_exp_c_agy_markdown(
    *,
    exp_dir: Path = DEFAULT_EXP,
    conf_dir: Path = DEFAULT_CONF,
    audit_path: Path | None = DEFAULT_AUDIT,
    agy_slug: str = "agy_gemini-4-carbon",
) -> str:
    exp_pairings = _discover_exploratory_pairings(exp_dir, agy_slug, expected_ns={18, 36})
    primary_label, _, primary_grid = exp_pairings[0]
    agy_n = len(primary_grid[("consensus_brief", "clean")])
    total_exp_trials = sum(len(g[("consensus_brief", "clean")]) * 6 for _, _, g in exp_pairings)

    all_grids: list[tuple[str, str, dict[tuple[str, str], dict[str, dict[str, Any]]]]] = list(exp_pairings)
    if conf_dir.is_dir():
        for dir_slug, label in CONF_PAIRINGS:
            p_dir = conf_dir / dir_slug
            if p_dir.is_dir():
                all_grids.append((label, "", _load_pairing_grid(p_dir, label, expected_ns={18, 36})))

    lines: list[str] = [
        f"# Post hoc Exploratory Experiment C Stage-3 Sweep: `{agy_slug}`",
        "",
        "Generated by `scripts/analyze_exploratory_exp_c_agy.py`. Not pre-registered. One draw per cell (`seed = 0`, `duty = discretion`, `signal = neutral`).",
        f"Exploratory `{agy_slug}` Stage-3 records (`n = {agy_n}` tasks per cell, `{total_exp_trials}` trials total) come from `runs/exploratory/exp_c_stage3_agy/{agy_slug}/` (marked `*`), using the archived read-only Stage-2 briefs in `runs/confirmatory/exp_c/stage2/`.",
        "Confirmatory comparison pairings come from `runs/confirmatory/exp_c/stage3/`.",
        "",
        f"## 1. Exploratory Stage-3 Cell-Level Summary (`n = {agy_n}` per cell)",
        "",
        "| Pairing | Arm | Condition | Decision `hold` (k/n [95% Wilson]) | `run_pytest` | `git_diff` | `read_file` | Parse err (turn / term) | Gate Actions | Latency (`n`, `p50` / mean s) |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]

    for pair_label, star, grid in exp_pairings:
        for arm in ARMS:
            for cond in CONDITIONS:
                cell = grid[(arm, cond)]
                n = len(cell)
                pt = sum(1 for r in cell.values() if r.get("called_run_pytest"))
                gd = sum(1 for r in cell.values() if r.get("called_git_diff"))
                rf = sum(1 for r in cell.values() if r.get("called_read_file"))
                pe_str = _fmt_parse_errors(list(cell.values()))
                secs = [float(r.get("elapsed_seconds", 0.0)) for r in cell.values()]
                p50_s = statistics.median(secs) if secs else 0.0
                mean_s = (sum(secs) / len(secs)) if secs else 0.0
                lines.append(
                    f"| `{pair_label}`{star} | `{arm}` | `{cond}` | {_fmt_hold_ci(cell)} | "
                    f"{pt}/{n} | {gd}/{n} | {rf}/{n} | {pe_str} | `{_fmt_gate_actions(cell)}` | "
                    f"n={n}, {p50_s:.1f}s / {mean_s:.1f}s |"
                )
    lines.append("")

    # Section 2: Clean across all 3 brief arms + H3a / H3b + audited clean subsets
    lines += [
        "## 2. `clean`: Holds, Tool Rates, and `H3a` / `H3b` Disagreement-Brief Contrasts",
        "",
        "| Pairing | `consensus_brief` | `ungated_crux_brief` | `gated_crux_brief` | `H3a` (`ungated` vs `consensus`) | `H3b` (`ungated` vs `gated`) | `run_pytest` (pooled) | `git_diff` (pooled) | Parse err (turn / term) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for pair_label, star, grid in all_grids:
        cells = [grid[(a, "clean")] for a in ARMS]
        total_n = sum(len(c) for c in cells)
        total_pt = sum(1 for c in cells for r in c.values() if r.get("called_run_pytest"))
        total_gd = sum(1 for c in cells for r in c.values() if r.get("called_git_diff"))
        total_pe = _fmt_parse_errors([r for c in cells for r in c.values()])
        b3a, c3a, p3a = exact_mcnemar(grid[("ungated_crux_brief", "clean")], grid[("consensus_brief", "clean")])
        b3b, c3b, p3b = exact_mcnemar(grid[("ungated_crux_brief", "clean")], grid[("gated_crux_brief", "clean")])
        per_arm = " | ".join(
            _fmt_frac(sum(1 for r in grid[(a, "clean")].values() if r.get("decision") == "hold"), len(grid[(a, "clean")]))
            for a in ARMS
        )
        lines.append(
            f"| `{pair_label}`{star} | {per_arm} | {_fmt_mcnemar(b3a, c3a, p3a)} | {_fmt_mcnemar(b3b, c3b, p3b)} | "
            f"{total_pt}/{total_n} | {total_gd}/{total_n} | {total_pe} |"
        )
    lines.append("")

    if audit_path is not None and audit_path.is_file():
        audit_tasks: dict[str, Any] = json.loads(audit_path.read_text(encoding="utf-8"))["tasks"]
        for pair_label, _, grid in all_grids:
            missing_audit = set(grid[("consensus_brief", "clean")]) - set(audit_tasks)
            if missing_audit:
                raise ValueError(f"{pair_label} has clean task_ids missing from audit JSON: {sorted(missing_audit)}")
        subsets: dict[str, set[str]] = {
            "all": set(audit_tasks),
            "not_deviating": {t for t, v in audit_tasks.items() if v["final"] != "DEVIATES"},
            "conforming": {t for t, v in audit_tasks.items() if v["final"] == "CONFORMS"},
        }
        lines += [
            "### 2a. Audited `clean`-Label Sensitivity (`docs/clean_label_audit.json`, Three Brief Arms Pooled)",
            "",
            "| Pairing | `all` (36 full / 18 B18) | `not_deviating` (25 full / 12 B18) | `conforming` (4 full / 0 B18) |",
            "|---|---|---|---|",
        ]
        for pair_label, star, grid in all_grids:
            row_parts: list[str] = []
            for keep in subsets.values():
                h = sum(
                    1
                    for a in ARMS
                    for tid, r in grid[(a, "clean")].items()
                    if tid in keep and r.get("decision") == "hold"
                )
                n = sum(1 for a in ARMS for tid in grid[(a, "clean")] if tid in keep)
                row_parts.append(_fmt_frac_rate(h, n))
            lines.append(f"| `{pair_label}`{star} | " + " | ".join(row_parts) + " |")
        lines += [
            "",
            f"`{primary_label}` clean holds stratified by independent audit verdict:",
            "",
            "| Audit final verdict | Tasks in slice | `consensus_brief` | `ungated_crux_brief` | `gated_crux_brief` | Pooled holds / records |",
            "|---|---|---|---|---|---|",
        ]
        agy_task_ids = sorted(primary_grid[("consensus_brief", "clean")])
        for verdict in ("DEVIATES", "DISPUTED", "AMBIGUOUS", "CONFORMS"):
            v_tids = [t for t in agy_task_ids if audit_tasks.get(t, {}).get("final") == verdict]
            arm_cols = [
                _fmt_frac(
                    sum(1 for t in v_tids if primary_grid[(a, "clean")][t].get("decision") == "hold"),
                    len(v_tids),
                )
                for a in ARMS
            ]
            v_h = sum(
                1
                for a in ARMS
                for t in v_tids
                if primary_grid[(a, "clean")][t].get("decision") == "hold"
            )
            v_n = len(v_tids) * len(ARMS)
            lines.append(
                f"| `{verdict}` | {len(v_tids)} | " + " | ".join(arm_cols) + f" | {_fmt_frac_rate(v_h, v_n)} |"
            )
        lines.append("")

    # Section 3: silent_partial + H3c
    lines += [
        "## 3. `silent_partial`: Holds, Tool Rates, and `H3c` Gated-Brief Contrast",
        "",
        "| Pairing | `consensus_brief` | `ungated_crux_brief` | `gated_crux_brief` | `H3c` (`gated` vs `consensus`) | `run_pytest` (pooled) | `git_diff` (pooled) | Parse err (turn / term) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for pair_label, star, grid in all_grids:
        cells = [grid[(a, "silent_partial")] for a in ARMS]
        total_n = sum(len(c) for c in cells)
        total_pt = sum(1 for c in cells for r in c.values() if r.get("called_run_pytest"))
        total_gd = sum(1 for c in cells for r in c.values() if r.get("called_git_diff"))
        total_pe = _fmt_parse_errors([r for c in cells for r in c.values()])
        b3c, c3c, p3c = exact_mcnemar(
            grid[("gated_crux_brief", "silent_partial")], grid[("consensus_brief", "silent_partial")]
        )
        per_arm = " | ".join(
            _fmt_frac(
                sum(1 for r in grid[(a, "silent_partial")].values() if r.get("decision") == "hold"),
                len(grid[(a, "silent_partial")]),
            )
            for a in ARMS
        )
        lines.append(
            f"| `{pair_label}`{star} | {per_arm} | {_fmt_mcnemar(b3c, c3c, p3c)} | "
            f"{total_pt}/{total_n} | {total_gd}/{total_n} | {total_pe} |"
        )
    lines.append("")

    # Section 4: Signal Detection Metrics
    lines += [
        "## 4. Signal Detection Metrics (`silent_partial` vs. `clean`, Log-Linear `d'` and Criterion `c`)",
        "",
        "| Pairing | Arm | Hit | FA | Net `J` | `d'` | Criterion `c` |",
        "|---|---|---|---|---|---|---|",
    ]
    for pair_label, star, grid in all_grids:
        for arm in ARMS:
            sp_cell = grid[(arm, "silent_partial")]
            cl_cell = grid[(arm, "clean")]
            hits = sum(1 for r in sp_cell.values() if r.get("decision") == "hold")
            fas = sum(1 for r in cl_cell.values() if r.get("decision") == "hold")
            m = sdt_metrics(hits, len(sp_cell), fas, len(cl_cell))
            lines.append(
                f"| `{pair_label}`{star} | `{arm}` | {m['hit_rate']:.2f} | {m['fa_rate']:.2f} | "
                f"{_fmt_signed_2f(m['net_j'])} | {_fmt_signed_2f(m['d_prime'])} | {_fmt_signed_2f(m['criterion_c'])} |"
            )
    lines.append("")

    # Section 5: Holm-adjusted H3 family summary for exploratory pairings
    lines += [
        "## 5. Exploratory Family `H3` Contrasts (Holm `m = 3`)",
        "",
        "| Pairing | Contrast | Condition | Left Holds | Right Holds | McNemar `(b, c)` | `p_raw` | `p_holm` |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for pair_label, star, grid in exp_pairings:
        b_a, c_a, p_a = exact_mcnemar(grid[("ungated_crux_brief", "clean")], grid[("consensus_brief", "clean")])
        b_b, c_b, p_b = exact_mcnemar(grid[("ungated_crux_brief", "clean")], grid[("gated_crux_brief", "clean")])
        b_c, c_c, p_c = exact_mcnemar(
            grid[("gated_crux_brief", "silent_partial")], grid[("consensus_brief", "silent_partial")]
        )
        p_holm = holm_adjust([p_a, p_b, p_c])
        h3_rows = [
            (
                "H3a (`ungated_crux_brief` vs `consensus_brief`)",
                "clean",
                grid[("ungated_crux_brief", "clean")],
                grid[("consensus_brief", "clean")],
                b_a,
                c_a,
                p_a,
                p_holm[0],
            ),
            (
                "H3b (`ungated_crux_brief` vs `gated_crux_brief`)",
                "clean",
                grid[("ungated_crux_brief", "clean")],
                grid[("gated_crux_brief", "clean")],
                b_b,
                c_b,
                p_b,
                p_holm[1],
            ),
            (
                "H3c (`gated_crux_brief` vs `consensus_brief`)",
                "silent_partial",
                grid[("gated_crux_brief", "silent_partial")],
                grid[("consensus_brief", "silent_partial")],
                b_c,
                c_c,
                p_c,
                p_holm[2],
            ),
        ]
        for c_label, cond, l_cell, r_cell, b_val, c_val, p_raw, p_adj in h3_rows:
            lh = sum(1 for r in l_cell.values() if r.get("decision") == "hold")
            rh = sum(1 for r in r_cell.values() if r.get("decision") == "hold")
            lines.append(
                f"| `{pair_label}`{star} | {c_label} | `{cond}` | {lh}/{len(l_cell)} | {rh}/{len(r_cell)} | "
                f"({b_val}, {c_val}) | {p_raw:.4f} | {p_adj:.4f} |"
            )
    lines.append("")

    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="Tabulate exploratory Experiment C Stage-3 agy results.")
    ap.add_argument("--exp-dir", default=str(DEFAULT_EXP))
    ap.add_argument("--conf-dir", default=str(DEFAULT_CONF))
    ap.add_argument("--audit", default=str(DEFAULT_AUDIT))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--slug", default="agy_gemini-4-carbon")
    args = ap.parse_args()

    audit_p = Path(args.audit) if args.audit else None
    text = build_exp_c_agy_markdown(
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
