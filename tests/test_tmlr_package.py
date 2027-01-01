"""Checks for the anonymized TMLR submission package (paper/tmlr, supplementary ZIP)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_tmlr_supplement as build  # noqa: E402
import check_tmlr_anonymity as anon  # noqa: E402

TEX = ROOT / "paper/tmlr/main.tex"
PDF = ROOT / "paper/tmlr/main.pdf"


def _in_git_checkout() -> bool:
    return subprocess.run(["git", "-C", str(ROOT), "rev-parse"], capture_output=True).returncode == 0


def _has_history() -> bool:
    """The release tag and the lock commit (absent from shallow CI clones)."""
    return _in_git_checkout() and build.has_ref(build.PAPER_REF) and build.has_ref(build.LOCK_REF)


def test_tmlr_source_has_no_identifying_strings():
    failures, _, _ = anon.scan_text(TEX.read_text(encoding="utf-8"), "tex")
    assert failures == []


def test_scanner_catches_the_public_author_block():
    failures, _, _ = anon.scan_text(
        "Kenny Wang, Independent Researcher, founder@cirwel.org, ORCID 0009-0006-7544-2374, "
        "https://github.com/cirwel/prose-is-not-a-gate-paper, doi 10.5281/zenodo.24740628",
        "probe",
    )
    names = {line.split(": ")[1] for line in failures}
    assert {"author given name", "author family name", "affiliation / handle", "ORCID", "Zenodo",
            "GitHub link", "email address", "self-description", "project repository slug"} <= names


def test_scanner_rejects_searchable_provenance_identifiers():
    failures, _, _ = anon.scan_text(
        "Prose Is Not a Gate, locked at f7ec48c, revised at ddc2df0 and 059850d, release paper-v1.1, "
        "session 01a1ea8b-c9d1-7640-b71d-501dd6dc953c",
        "probe",
    )
    names = {line.split(": ")[1] for line in failures}
    assert {"protocol working title", "lock commit hash", "revision commit hash", "public release tag",
            "review session or consultation ID"} <= names


def test_scanner_allows_cited_author_and_reserved_domains():
    text = "Yangjun Ruan, Honghua Dong, Andrew Wang. https://github.com/a2aproject/A2A user@example.org"
    failures, _, allowed = anon.scan_text(text, "probe")
    assert failures == [] and len(allowed) == 3


def test_final_mode_fails_on_draft_markers():
    failures, _, _ = anon.scan_text("[DRAFT: x] [AUTHOR: y]", "probe", final=True)
    assert len(failures) == 2


def test_redactions_still_match_their_sources():
    for path, rules in build.REDACTIONS.items():
        text = (ROOT / path).read_text(encoding="utf-8")
        for old, _new, expected in rules:
            assert text.count(old) == expected, (path, old)
    ledger = (ROOT / "CLAIMS-LEDGER.md").read_text(encoding="utf-8")
    assert build.LEDGER_SECTION4_START in ledger and build.LEDGER_SECTION4_END in ledger


@pytest.mark.skipif(not _in_git_checkout(), reason="needs the git checkout")
def test_every_neutral_label_rule_matches_the_packed_documents():
    members = [(p, (ROOT / p).read_bytes()) for p in build.select(build.tracked_files(), followup=False)]
    build.neutralize(members)  # raises SystemExit if a rule matches nothing


@pytest.mark.skipif(not _in_git_checkout(), reason="needs the git checkout")
def test_selection_leaves_out_manuscript_metadata_and_tools():
    chosen = set(build.select(build.tracked_files(), followup=True))
    assert not any(p.startswith("paper/") for p in chosen)
    assert not {"README.md", "CITATION.cff", ".zenodo.json"} & chosen
    assert not build.EXCLUDE & chosen
    assert sum(p.startswith("runs/confirmatory/") and p.endswith(".json") for p in chosen) == 6012
    without = set(build.select(build.tracked_files(), followup=False))
    assert build.FOLLOWUP & chosen and not build.FOLLOWUP & without
    assert not any(build.FOLLOWUP_NAME.search(Path(p).name) for p in without)
    assert build.select(["docs/scope-merge-notes.md", "scripts/plot_factorial.py", "docs/REVIEWS.md"],
                        followup=False) == ["docs/REVIEWS.md"]


@pytest.mark.skipif(not _has_history(), reason="needs the release tag and the lock commit")
def test_built_archive_is_anonymous_and_within_limit(tmp_path):
    out = tmp_path / "supplementary.zip"
    subprocess.run([sys.executable, str(ROOT / "scripts/build_tmlr_supplement.py"), "--out", str(out)],
                   check=True, capture_output=True)  # default: the submission, without the follow-up
    assert out.stat().st_size < build.ZIP_LIMIT_BYTES
    failures, _, _, scanned = anon.scan_zip(out)
    assert failures == [] and scanned > 6000
    with zipfile.ZipFile(out) as zf:
        names = set(zf.namelist())
        readme = zf.read("supplementary/README.md").decode("utf-8")
        prompts = zf.read("supplementary/repohandoff/prompts.py")
        receiver = zf.read("supplementary/repohandoff/receiver.py")
        inventory = json.loads(zf.read("supplementary/lock/lock-tree-inventory.json"))
        locked = zf.read("supplementary/lock/HYPOTHESES.locked.md").decode("utf-8")
        diff = zf.read("supplementary/lock/HYPOTHESES.lock-to-archive.diff").decode("utf-8")
    assert "supplementary/scripts/check_tmlr_anonymity.py" not in names
    assert not any("scope_merge" in n or "factorial" in n for n in names)
    assert "follow-up" not in readme.lower()
    # Shared modules are packed as the paper ran them, without the follow-up's additions.
    released = build.files_at(build.PAPER_REF)
    assert prompts == released["repohandoff/prompts.py"] and receiver == released["repohandoff/receiver.py"]
    assert b"FACTORIAL" not in prompts and b"model_call" not in receiver
    # Lock materials: the tree held no confirmatory output, and only the deviation log changed.
    assert inventory["paths_under_runs_or_results"] == [] and inventory["file_count"] == 21
    assert "## 4. Post-Lock Deviations Log" in locked and "[working title withheld" in locked
    changed = [line for line in diff.splitlines() if line[:1] in "+-" and not line.startswith(("+++", "---"))]
    assert changed and all(line.startswith("+") for line in changed[1:])
    assert changed[0].startswith("-None at pre-registration lock")
    # Later disclosures travel with the archive, and their commit references are neutral.
    with zipfile.ZipFile(out) as zf:
        hypotheses = zf.read("supplementary/HYPOTHESES.md").decode("utf-8")
        ledger = zf.read("supplementary/CLAIMS-LEDGER.md").decode("utf-8")
    assert "2027-01-01 (disclosure after review" in hypotheses and "ollama_repeat_abort" in hypotheses
    assert "## 10. Disclosure of 2027-01-01" in ledger and "[data commit]" in ledger


@pytest.mark.skipif(not PDF.is_file() or shutil.which("pdftotext") is None, reason="needs the built PDF and pdftotext")
def test_rendered_pdf_is_anonymous():
    failures, _, _ = anon.scan_text(anon.pdf_text(PDF), "pdf")
    assert failures == []
