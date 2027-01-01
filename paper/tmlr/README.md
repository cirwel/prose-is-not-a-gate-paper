# TMLR submission version (anonymized, not submitted)

This directory holds the double-blind TMLR version of the manuscript. Nothing here has been uploaded anywhere. The public manuscript (`../main.tex`, `../main.pdf`, release `paper-v1.1`) is unchanged.

**Status: draft.** The first-page language-model footnote and Appendix G are marked DRAFT in red and contain a placeholder for the author's own account of the author's role. `scripts/check_tmlr_anonymity.py --final` fails until both are finalized.

## Files

- `main.tex`, `main.pdf`: the anonymized manuscript in the official TMLR style. `tmlr.sty`, `tmlr.bst` and `fancyhdr.sty` are unmodified copies from `JmlrOrg/tmlr-style-file` (linked from the TMLR author guide), commit `7bf90efe3a0debbba703c05c43f3ff7e4d4a2992`, fetched 2027-01-01; their license is `TMLR-STYLE-LICENSE`. The bibliography is `../references.bib` and the figures are `../../figures/`, shared with the public version.
- `SUPPLEMENT-README.md`: the README placed at the root of the supplementary archive.
- `dist/supplementary.zip`: built by `scripts/build_tmlr_supplement.py`; not tracked. The build is deterministic.

## Build and check

```bash
cd paper/tmlr
pdflatex main.tex && bibtex main && pdflatex main.tex && pdflatex main.tex
cd ../..
python3 scripts/check_tmlr_anonymity.py --tex paper/tmlr/main.tex --pdf paper/tmlr/main.pdf
python3 scripts/build_tmlr_supplement.py            # writes and scans paper/tmlr/dist/supplementary.zip
python3 scripts/build_tmlr_supplement.py --no-followup   # if Appendix H is dropped (\followupfalse)
# before uploading, after finalizing the footnote and Appendix G:
python3 scripts/check_tmlr_anonymity.py --final --pdf paper/tmlr/main.pdf --zip paper/tmlr/dist/supplementary.zip
```

The checker scans the rendered text, the PDF metadata and every decompressible PDF stream, and every file in the ZIP including the nested trial archive. It reports the protocol's working title, release tags and the lock commit hash as warnings, not failures (see open decisions).

## Relation to `paper-v1.1`

No experiment, result or claim was added. The corrections in `CLAIMS-LEDGER.md` sections 6 to 9 are all in `paper-v1.1` and carry over unchanged.

- **Format.** TMLR style (10 pt, author-year citations, table captions above tables). The abstract, five paragraphs in `paper-v1.1`, is one paragraph because the template requires it; its wording is unchanged.
- **Anonymization.** The author block, PDF author metadata, repository URL, Zenodo DOI and release tags are removed. Three references to "the repository" now say "the supplementary archive". Section 8 is now "Reproducibility". The AI-use sentence of `paper-v1.1` Section 8 is replaced by the first-page footnote and Appendix G.
- **Moved to appendices** (text moved verbatim; the body keeps a short summary built from sentences already in `paper-v1.1`):
  - Section 3.2, second paragraph (retry changes, reuse of 396 Experiment A records, spend reconciliation, parse-error scoring) goes to Appendix D. The lock statement and a summary stay in the body.
  - Experiment A item 3, the breakdown of holds on clean-labelled patches by audit group and model, goes to Appendix C.
  - Experiment B item 4, the full post hoc arm paragraph and Table 9, goes to Appendix E. The body keeps the abstract's account of the arm.
  - Part 2: the classifier and exit-code detail of item 1, the full text of items 2 to 4, and Figure 3 go to Appendix F.
- **Added.** Appendix G, the record of language-model assistance (DRAFT), and Appendix H, a pointer to the later scope/merge follow-up with no results (toggle `\followupfalse` in `main.tex`).
- **Length.** Main text runs from page 1 to page 12 (references begin on page 12); 22 pages in total.

## Open decisions for the author

1. Title: kept as in `paper-v1.1`, which is public under the same title. TMLR allows preprints, but the title lets reviewers find the named version.
2. The first-page footnote and Appendix G: factual wording drafted from the repository's records, with a placeholder for the author's own role. TMLR's FAQ expects the ideas, claims and results to be human-sourced.
3. Appendix H and the follow-up material in the ZIP: included by default.
4. Smaller points: first-person singular "I"; the working title *Prose Is Not a Gate* and the lock commit hash, kept for traceability; the review record and claims ledger in the ZIP, redacted.
