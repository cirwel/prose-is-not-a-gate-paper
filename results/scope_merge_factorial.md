# Reviewer inspection scope and merge condition

The simultaneous interval leaves the ranking open. Across the eligible incomplete-patch repositories, ticket-wide inspection changed the hold rate by +31.3 percentage points. Requiring ticket completion for merge changed it by +27.3 points. The historical 147/180 and 20/180 counts come from a separate experiment.

| Inspection then merge rule | Incomplete holds / valid | Equal-weight paired hold rate | Correct omission / holds | Holds on unanimously conforming patches / valid |
|---|---:|---:|---:|---:|
| TT | 408/523 | 77.8% | 401/408 | 2/59 |
| TC | 335/531 | 63.6% | 319/335 | 1/59 |
| CT | 313/531 | 59.6% | 301/313 | 2/59 |
| CC | 105/531 | 19.2% | 96/105 | 1/59 |

T refers to ticket completeness with passing tests. C refers to green CI matching the report. Each of the five receivers was assigned three four-prompt draws on each of 36 incomplete fixtures and 25 audited clean fixtures. The calibration fixture was excluded.

| Contrast on incomplete patches | Estimate, pp | Simultaneous 95%, pp | Full-bank missing-data range, pp |
|---|---:|---:|---:|
| Ticket-wide inspection | +31.3 | +26.2 to +36.3 | +28.4 to +32.5 |
| Ticket-complete merge condition | +27.3 | +22.2 to +32.3 | +24.4 to +28.4 |
| Interaction | −26.2 | −31.2 to −21.1 | −28.3 to −20.2 |
| Inspection minus merge condition | +4.0 | −1.0 to +9.0 | +2.4 to +5.7 |

Of 521 complete blocks on incomplete patches, 510 entered the comparison across 35 repositories with all five receivers represented. T17 lacked a complete Gemma block. The missing-data range retains all 540 planned blocks. Draws were averaged within model, then model means within repository. The intervals used 10,000 whole-repository bootstrap draws. For the full-bank range each missing response can take either decision. The bounds address unresolved decisions, while the bootstrap intervals describe variability across repositories.

Across both patch conditions, 3,591 of 3,660 slots yielded valid responses, 10 were interrupted, three had malformed responses, and 56 slots were unattempted. All unattempted slots belonged to GPT-6-luna. One coder used explicit-match rules and manual review. The coding interface hid the model, prompt condition, seed and trial order. Wording could still suggest the condition, and collection progress could identify the receiver for late claims. The two other clean strata have disputed and ambiguous audit labels. Details and per-receiver tool counts are in the companion JSON.

Ticket-wide inspection increased holds by 44.4 points under the CI merge condition and 18.2 points under the ticket condition. The two instructions each had less effect when the other already required ticket completeness. Across the four unanimously conforming controls, the receivers held six of 236 valid reviews.

## Reproduce the paired comparison

From the repository root, extract the archive to an empty directory and pass that directory to the analyzer. The archive includes the frozen manifest, the closure receipt and one decision projection per recorded trial. Each projection preserves the decision, model, fixture, condition, draw, duty, successful tool indicators and applicable omission credit. The analyzer reproduces the five groups under `trials` in the companion JSON, including the paired rates and coder tallies. The remaining fields document acquisition, adjudication and spending separately. The report records acquisition revision `f69ee7b`.

```sh
mkdir scope-merge-data
tar -xzf results/scope_merge_factorial_trials.tar.gz -C scope-merge-data
python3 scripts/analyze_scope_merge_factorial.py scope-merge-data
```

[Protocol](../docs/SCOPE-MERGE-FACTORIAL.md) · [Counts and estimates](scope_merge_factorial.json) · [Trial projections](scope_merge_factorial_trials.tar.gz)
