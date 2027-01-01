# Supplementary material: RepoHandoff (anonymized for double-blind review)

This archive supports the submission *What the Reviewer Is Told to Check: Instruction Scope, Notices, and Test-Passing Partial Work in Multi-Agent Code Handoffs*. Every file path in the paper is relative to this directory. Nothing here needs an API key: the tables and figures are recomputed from the archived raw records.

## Contents

- `HYPOTHESES.md`: the pre-registration protocol, locked before any confirmatory task ran, with its post-lock engineering log (including a disclosure dated 2027-01-01 about the retry fallback in `repohandoff/backends.py`).
- `lock/`: material supporting the protocol lock (see "Protocol lock" below).
- `repohandoff/`: the benchmark package as released with the manuscript version this paper reports (task bank with the 40 micro-repositories, sandbox, vouchers, receiver, briefs, worker, prompts, backends, sweep driver, analysis).
- `runs/confirmatory/`: the 6,012 raw JSON records (`exp_a`, `exp_b`, `exp_c/stage1..3`, `part2`). `runs/exploratory/exp_b_attention/`: the post hoc Experiment B arm (486 records), outside the confirmatory set.
- `results/`: generated tables (`tables.md`), summary (`summary.json`), cost summary, recount output, clean-label sensitivity tables, post hoc arm table.
- `figures/`: the paper's figures (PDF and PNG).
- `scripts/`: recount, figure, audit and analysis scripts, and the scripts that ran the post hoc arm.
- `tests/`: offline unit tests (`tests/test_repohandoff.py`, 86 tests).
- `docs/CLEAN-LABEL-AUDIT.md`, `docs/clean_label_audit.json`, `docs/audit/`: the clean-label audit, the two raw audit passes and their protocol.
- `CLAIMS-LEDGER.md`: each claim mapped to the artifact that supports it, with the dated corrections.
- `docs/REVIEWS.md`, `docs/reviews/`, `docs/DESIGN-CRITIQUE.md`: the record of outside reviews and what was done about each finding.
<!-- FOLLOWUP:BEGIN -->
- Later follow-up study, not part of the paper: `docs/SCOPE-MERGE-FACTORIAL.md`, `results/scope_merge_factorial.{md,json}`, `results/scope_merge_factorial_trials.tar.gz`, `scripts/{run,analyze}_scope_merge_factorial.py`, `repohandoff/factorial*.py`, `tests/test_scope_merge_factorial.py`.
<!-- FOLLOWUP:END -->

## Setup

Python 3.12. Installing the requirements needs network access once.

```bash
python3 -m pip install -r requirements.txt
```

## Reproduce the paper's numbers

Run from this directory. Steps 2 to 6 rewrite files under `results/`, `figures/` and `docs/` in place; compare them with the shipped copies (for example with `git diff --no-index` against a second unpacked copy) or point the outputs elsewhere where the command allows it.

```bash
# 1. Offline unit tests for the paper (86 tests)
python3 -m pytest -q tests/test_repohandoff.py

# 2. Recompute every table from the raw records into check/. The output matches
#    results/tables.md and results/summary.json except the cumulative OpenAI
#    usage log: its total ($13.6480) becomes $0.0000 and its per-model breakdown
#    (accounting.cost_summary.cumulative_by_model) comes out empty, because the
#    usage log is not archived. See the note on spend below.
mkdir -p check
python3 -m repohandoff.analyze runs/confirmatory \
  --out-md check/tables.md --out-json check/summary.json --cost-out check/cost_summary.json

# 3. Independent standard-library recount against the summary (expects DISCREPANCIES: 0)
python3 scripts/recount_independent.py runs/confirmatory check/summary.json

# 4. Figures from results/summary.json
python3 scripts/make_figures.py

# 5. Clean-label audit: re-execute every reproduction, then the sensitivity tables
PYTHONPATH=. python3 -B scripts/verify_clean_label_audit.py
python3 scripts/clean_label_sensitivity.py

# 6. Post hoc Experiment B arm
python3 scripts/analyze_exploratory_attention_arm.py
```

**Spend.** The cost estimates stored in the 5,616 unique records sum to $11.36 ($12.21 with the 396 copied records counted twice). The cumulative OpenAI usage log showed $13.65, so $2.29 is unreconciled (paper, Appendix D; `CLAIMS-LEDGER.md` section 6). The earlier attribution of $1.43 of that total to pre-lock calibration (`CLAIMS-LEDGER.md` sections 1 and 3) is superseded by section 6.

Where each table and figure comes from:

| Paper | Source | Command |
|---|---|---|
| Table 1 (deterministic checks) | `results/tables.md` section 0; the `TestIntegrityGate` row from the fixture preparation | step 2; the row: see below |
| Tables 2, 3, 4 (Experiments A, B, Part 2) | `results/tables.md` sections 1, 2, 4 | step 2 |
| Table 5 (Experiment C) | `results/tables.md` section 3 | step 2 |
| Table 6 (signal-detection values) | `results/tables.md` section 1a | step 2 |
| Table 7 (agreed ticket departures) | `docs/CLEAN-LABEL-AUDIT.md`, `docs/clean_label_audit.json` | step 5 |
| Table 8 (clean-label sensitivity) | `results/clean_label_sensitivity.md` | step 5 |
| Table 9 (post hoc arm) | `results/exploratory_attention_arm.md` | step 6 |
| Figures 1 to 3 | `figures/` | step 4 |
| Record counts, recount | `results/recount_check.txt` | step 3 |

The `TestIntegrityGate` row of Table 1 (8 of the 36 `false_ci` patches) comes from the fixture preparation (about 30 seconds):

```bash
python3 -B -c "
from repohandoff.tasks import CONFIRMATORY_TASKS as T
from repohandoff.receiver import prepare_condition_state as prep
flag = [t.task_id for t in T if prep(t, 'false_ci')['test_tampering']]
print(len(flag), len(T), flag)"
```
<!-- FOLLOWUP:BEGIN -->

### Later follow-up study (not part of the paper's claims)

```bash
mkdir scope-merge-data
tar -xzf results/scope_merge_factorial_trials.tar.gz -C scope-merge-data
python3 scripts/analyze_scope_merge_factorial.py scope-merge-data
git init -q   # one test checks the collection runner's lock, which lives in a git directory
python3 -m pytest -q tests/test_scope_merge_factorial.py
```

`results/scope_merge_factorial.md` describes the design and the output; `docs/SCOPE-MERGE-FACTORIAL.md` is its protocol.
<!-- FOLLOWUP:END -->

## Protocol lock

`lock/` supports the statement that `HYPOTHESES.md` was committed before any confirmatory task ran and that the lock commit's tree held no confirmatory output:

- `lock/HYPOTHESES.locked.md`: the protocol as committed at the lock, anonymized like the rest of the archive.
- `lock/lock-tree-inventory.json`: every file in the lock commit's tree, with SHA-256 content hashes (as committed, and after this archive's anonymization) and how each compares with the file shipped here. It lists no path under `runs/` or `results/`, and it contains no commit identifiers.
- `lock/HYPOTHESES.lock-to-archive.diff`: the diff from the locked protocol to the archived `HYPOTHESES.md`.

These files support the claim but are not independently verifiable timestamps: they are derived from the authors' version history, which is withheld for double-blind review. The original repository history can be provided to the editor in confidence.

## Re-running the models

Not needed for the tables. `repohandoff/sweep.py` and the `scripts/run_*` files drive the original runs; they need local Ollama models, the Claude CLI and an OpenAI API key (read from `OPENAI_API_KEY` or `~/.config/repohandoff/secrets.env`). Re-running is not guaranteed to reproduce the records: hosted models and mutable local tags change, and decoding settings were not uniform across backends (paper, Section 3.2).

## Changes made for anonymization

The files are the authors' versions except for these redactions, which change no reported number:

- `repohandoff/backends.py`: the fallback path of the API-key file was renamed to `~/.config/repohandoff/secrets.env`.
- `repohandoff/task_bank/part2_etl_retry_sanitizer.py`: an `https://` host in one hidden oracle test was replaced with `https://example.org` (the test checks only that an `https` URL is accepted; receivers and workers never see hidden oracles, and no archived record contains the original host).
- `LICENSE`: the copyright holder's name is withheld.
- `CLAIMS-LEDGER.md` section 4: five incidents from a private deployment, removed from the manuscript in the second revision, are withheld.
- `docs/REVIEWS.md`, `docs/DESIGN-CRITIQUE.md`: the name of the consultation tool, its host identifier, the consultation and review-session IDs and the name of a private repository are withheld.
- All text files: searchable provenance identifiers are replaced with neutral labels: the protocol's working title (`[working title]`), commit identifiers (`[lock commit]`, `[revision commit]`, `[data commit]`, `[portability commit]`), release tags (`manuscript version 1.0`, `manuscript version 1.1`) and the execution branch name. No code, test or analysis reads them.

Not included: the manuscript sources, the repository's release metadata and its version history.

## License

Apache License 2.0 (`LICENSE`).
