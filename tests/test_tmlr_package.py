"""Checks for the anonymized TMLR submission package (paper/tmlr, supplementary ZIP)."""

from __future__ import annotations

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
        "Prose Is Not a Gate, locked at f7ec48c, revised at ddc2df0, release paper-v1.1, "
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


@pytest.mark.skipif(not _in_git_checkout(), reason="needs the git checkout")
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
    assert "supplementary/scripts/check_tmlr_anonymity.py" not in names
    assert not any("scope_merge" in n or "factorial" in n for n in names)
    assert "follow-up" not in readme.lower()


@pytest.mark.skipif(not PDF.is_file() or shutil.which("pdftotext") is None, reason="needs the built PDF and pdftotext")
def test_rendered_pdf_is_anonymous():
    failures, _, _ = anon.scan_text(anon.pdf_text(PDF), "pdf")
    assert failures == []
