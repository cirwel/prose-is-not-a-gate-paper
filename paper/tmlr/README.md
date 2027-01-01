# TMLR submission version (anonymized, not submitted)

This directory holds the double-blind TMLR version of the manuscript. Nothing here has been uploaded anywhere. The public manuscript (`../main.tex`, `../main.pdf`, release `paper-v1.1`) is unchanged.

**Status: draft.** The first-page language-model footnote and Appendix G are marked DRAFT in red and contain a placeholder for the author's own account of the author's role. `scripts/check_tmlr_anonymity.py --final` fails until both are finalized.

## Files

- `main.tex`, `main.pdf`: the anonymized manuscript in the official TMLR style. `tmlr.sty`, `tmlr.bst` and `fancyhdr.sty` are unmodified copies from `JmlrOrg/tmlr-style-file` (linked from the TMLR author guide), commit `7bf90efe3a0debbba703c05c43f3ff7e4d4a2992`, fetched 2027-01-01; their license is `TMLR-STYLE-LICENSE`. The bibliography is `../references.bib` and the figures are `../../figures/`, shared with the public version.
- `SUPPLEMENT-README.md`: the README placed at the root of the supplementary archive.
- `dist/supplementary.zip`: built by `scripts/build_tmlr_supplement.py`; not tracked. The build is deterministic. It packs files from the `paper-v1.1` release tree, so code shared with the later follow-up (`repohandoff/prompts.py`, `repohandoff/receiver.py`) is packed as the paper ran it. `HYPOTHESES.md` and `CLAIMS-LEDGER.md` come from the working tree, so the archive carries the disclosure dated 2027-01-01. It also adds `lock/`: an anonymized copy of the locked protocol, an inventory of the lock commit's tree with content hashes and no commit identifiers, and the diff from the locked to the archived protocol. The build needs the full git history (the release tag and the lock commit).

## Build and check

```bash
cd paper/tmlr
pdflatex main.tex && bibtex main && pdflatex main.tex && pdflatex main.tex
cd ../..
python3 scripts/check_tmlr_anonymity.py --tex paper/tmlr/main.tex --pdf paper/tmlr/main.pdf
python3 scripts/build_tmlr_supplement.py      # writes and scans paper/tmlr/dist/supplementary.zip
# before uploading, after finalizing the footnote and Appendix G:
python3 scripts/check_tmlr_anonymity.py --final --pdf paper/tmlr/main.pdf --zip paper/tmlr/dist/supplementary.zip
```

The checker scans the rendered text, the PDF metadata and every decompressible PDF stream, and every file in the ZIP, including nested archives. It fails on author identity and on searchable provenance identifiers: the protocol's working title, release tags, commit hashes, the execution branch name, and review-session and consultation IDs. Any other UUID is reported as a warning.

The submission covers only the pre-registered study. The later scope/merge follow-up is left out of both the PDF (`\followupfalse`) and the ZIP, including any file whose name mentions it. `\followuptrue` together with `build_tmlr_supplement.py --with-followup` (which packs the tracked working tree) restores its pointer appendix and files.

## Relation to `paper-v1.1`

No experiment, result or claim was added. The corrections in `CLAIMS-LEDGER.md` sections 6 to 9 are all in `paper-v1.1` and carry over unchanged.

- **Format.** TMLR style (10 pt, author-year citations, table captions above tables).
- **Abstract.** Shortened from about 750 words to 294. It keeps the central contrast, the main limitations and the practical implication, using only claims and numbers from `paper-v1.1`; the final sentence is the heading of Section 7.2, item 1.
- **Anonymization.** The author block, PDF author metadata, repository URL, Zenodo DOI and release tags are removed. Two references to "the repository" now say "the supplementary archive". The working title and the lock commit hash are withheld, and the text says so in the introduction, Section 3.2 and Section 8. Section 3.2 points to the lock materials in `lock/`. It says they support the lock statement but are not independently verifiable timestamps, and that the original repository history can be provided to the editor in confidence. Section 8 promises reproduction of the experimental results behind Tables 1 to 9 and Figures 1 to 3. Table 10, the language-model record, rests partly on withheld delivery records. Section 8 is now "Reproducibility". The AI-use sentence of `paper-v1.1` Section 8 is replaced by the first-page footnote and Appendix G.
- **Moved to appendices.** Text moved verbatim. Where the body keeps a summary, it uses `paper-v1.1` sentences verbatim or a cross-reference that makes no claim.
  - Section 3.2, second paragraph (retry changes, records copied from Experiment A, spend, parse-error scoring): to Appendix D. The body keeps the lock statement and a cross-reference.
  - Experiment B item 4, the full post hoc arm and Table 9: to Appendix E. The body keeps two sentences of the `paper-v1.1` abstract and two of the original item, verbatim.
  - Figure 3 (Part 2 outcomes by model): to Appendix F.
- **Added.** Appendix G, a summary of the principal uses of language models (DRAFT). It cites the review records and, where those do not support an attribution, the pull-request delivery records, and lists drafting and delivery stamps separately.
- **Disclosure after review (2027-01-01).** Appendix D discloses the retry-exhaustion fallback in `repohandoff/backends.py`: a placeholder reply instead of an error, added during confirmatory collection. It gives the fallback's possible effect (at most the 8 receiver parse-error records and the 32 unfinished Ollama worker runs already counted), the appended final-attempt instruction and the post-run `sandbox.py` change. The same disclosure is a dated entry in `HYPOTHESES.md` section 4 and section 10 of `CLAIMS-LEDGER.md`; the public `paper-v1.1` manuscript is not revised.
- **Length.** Main text runs from page 1 to page 12 (references begin on page 12); 22 pages in total. The abstract fits on page 1.

## Open decisions for the author

1. Title: kept as in `paper-v1.1`, which is public under the same title. TMLR allows preprints, but the title lets reviewers find the named version.
2. The first-page footnote and Appendix G: factual wording drafted from the repository's records, with a placeholder for the author's own role. TMLR's FAQ expects the ideas, claims and results to be human-sourced.
3. Smaller points: first-person singular "I"; the review record and claims ledger in the ZIP, redacted.
