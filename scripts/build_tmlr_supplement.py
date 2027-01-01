#!/usr/bin/env python3
"""Build the anonymized supplementary ZIP for the TMLR submission.

The archive holds the code, raw records, results, figures and audit material that
reproduce the paper's tables, plus paper/tmlr/SUPPLEMENT-README.md as its README.md.
Only files tracked by git are packed. A fixed list of literal redactions removes the
strings that identify the author; every redaction must match exactly, so a change to
a source file makes the build fail instead of silently shipping the original. The
finished archive is scanned with scripts/check_tmlr_anonymity.py and must pass.

The ZIP is deterministic (sorted members, fixed timestamps and modes), so its
SHA-256 identifies the content.

  python3 scripts/build_tmlr_supplement.py                   # the submission: paper material only
  python3 scripts/build_tmlr_supplement.py --with-followup   # also the later scope/merge follow-up
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_tmlr_anonymity  # noqa: E402

DEFAULT_OUT = ROOT / "paper/tmlr/dist/supplementary.zip"
README_TEMPLATE = ROOT / "paper/tmlr/SUPPLEMENT-README.md"
ZIP_LIMIT_BYTES = 100 * 1000 * 1000  # TMLR: up to 100 MB of supplementary material

INCLUDE_PREFIXES = (
    "HYPOTHESES.md",
    "CLAIMS-LEDGER.md",
    "LICENSE",
    "requirements.txt",
    "repohandoff/",
    "scripts/",
    "tests/",
    "runs/",
    "results/",
    "figures/",
    "docs/",
)

# Never packed: the manuscript sources carry the author block, the release metadata
# names the author and archive, and these tools contain the strings they look for.
EXCLUDE = {
    "scripts/check_manuscript_hygiene.py",
    "scripts/check_tmlr_anonymity.py",
    "scripts/build_tmlr_supplement.py",
    "tests/test_tmlr_package.py",
}

FOLLOWUP = {
    "docs/SCOPE-MERGE-FACTORIAL.md",
    "results/scope_merge_factorial.json",
    "results/scope_merge_factorial.md",
    "results/scope_merge_factorial_trials.tar.gz",
    "scripts/analyze_scope_merge_factorial.py",
    "scripts/run_scope_merge_factorial.py",
    "tests/test_scope_merge_factorial.py",
    "repohandoff/factorial.py",
    "repohandoff/factorial_backends.py",
}

WITHHELD = "[withheld for double-blind review]"

# path -> [(old, new, expected count)]
REDACTIONS: dict[str, list[tuple[str, str, int]]] = {
    "LICENSE": [
        ("Copyright 2026 Kenny Wang", f"Copyright 2026 the authors (names {WITHHELD})", 1),
    ],
    "repohandoff/backends.py": [
        ('Path.home() / ".config/cirwel/secrets.env"', 'Path.home() / ".config/repohandoff/secrets.env"', 1),
        ("~/.config/cirwel/secrets.env", "~/.config/repohandoff/secrets.env", 1),
    ],
    # A URL inside one hidden oracle test; any https host exercises the same check.
    "repohandoff/task_bank/part2_etl_retry_sanitizer.py": [
        ("https://cirwel.org", "https://example.org", 3),
    ],
    "docs/REVIEWS.md": [
        ("`claude:host-adapter` (`anthropic`, thorough effort) via `unitares-governance:consult`",
         f"an Anthropic model (thorough effort) via a cross-model consultation tool (tool name {WITHHELD})", 2),
        ("`d2e9d95b-f160-40db-b03e-d7ff3f421e87`", WITHHELD, 1),
        ("`f912a8c6-5c02-4948-b9d4-5bf87dc695aa`", WITHHELD, 1),
        ("session `01a1ea8b-c9d1-7640-b71d-501dd6dc953c`", f"session ID {WITHHELD}", 1),
        ("deployment (`cirwel/fleet-ops`)", f"deployment (repository name {WITHHELD})", 1),
        ("Updated manuscript title to foreground duty narrowing, verification notices, and programmatic crux gates accurately",
         "Updated the manuscript title (wording withheld for double-blind review)", 1),
    ],
    "docs/DESIGN-CRITIQUE.md": [
        ('`unitares-governance:consult(purpose="critique", privacy="cloud_allowed", host_id="claude:host-adapter")`',
         f"cross-model consultation tool, purpose `critique`, Anthropic host (tool name {WITHHELD})", 1),
        ("`d2e9d95b-f160-40db-b03e-d7ff3f421e87`", WITHHELD, 1),
    ],
}

# Searchable provenance identifiers, replaced with neutral labels in every packed
# text file: the protocol's working titles, commit identifiers, release tags and the
# execution branch. No code, test or analysis reads them. Applied in order; each
# rule must match somewhere in the archive.
WORKING_TITLE = "[working title withheld for double-blind review]"
NEUTRAL_LABELS: list[tuple[str, str]] = [
    ("Prose Is Not a Gate: How Provenance Badges, Check Notices, and Disagreement Briefs "
     "Miscalibrate Multi-Agent Software Handoffs", WORKING_TITLE),
    ("Prose Is Not a Gate: Duty Narrowing, Verification Notices, and Programmatic Crux Gates "
     "in Multi-Agent Software Handoffs", WORKING_TITLE),
    ("Prose Is Not a Gate", "[working title]"),
    ("f7ec48cde6c7ddcf99c52f4fe0625e7ff25525c9", "[lock commit]"),
    ("f7ec48c", "[lock commit]"),
    ("ddc2df0", "[revision commit]"),
    ("`paper-v1.0`", "manuscript version 1.0"),
    ("`paper-v1.1`", "manuscript version 1.1"),
    ("`gemini/confirmatory-and-paper-1117`", "[execution branch]"),
]
NEUTRAL_SUFFIXES = {".md", ".txt", ".json"}

# CLAIMS-LEDGER.md section 4 describes incidents in the author's private deployment.
# It was removed from the manuscript in the second revision (ledger section 7) and
# is replaced here as a whole.
LEDGER_SECTION4_START = "## 4. Descriptive Field Cases: Multi-Agent Git Infrastructure (`cirwel/fleet-ops`)"
LEDGER_SECTION4_END = "## 5. Scope & Non-Claims"
LEDGER_SECTION4_REPLACEMENT = (
    "## 4. Descriptive Field Cases (withheld for double-blind review)\n\n"
    "> This section listed five engineering incidents from a single private, author-operated deployment, "
    "with commit references in that private repository. They were never evidence for the experimental "
    "claims and were removed from the manuscript in the second revision (section 7 below). The section is "
    "withheld here because it identifies the deployment.\n\n---\n\n"
)


def tracked_files() -> list[str]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], check=True, capture_output=True).stdout
    return sorted(p for p in out.decode("utf-8").split("\0") if p)


def select(files: list[str], followup: bool) -> list[str]:
    chosen = []
    for path in files:
        if not any(path == p or (p.endswith("/") and path.startswith(p)) for p in INCLUDE_PREFIXES):
            continue
        if path in EXCLUDE or "__pycache__" in path or path.endswith(".pyc"):
            continue
        if not followup and path in FOLLOWUP:
            continue
        chosen.append(path)
    return chosen


def redact(path: str, data: bytes) -> bytes:
    if path == "CLAIMS-LEDGER.md":
        text = data.decode("utf-8")
        start = text.index(LEDGER_SECTION4_START)
        end = text.index(LEDGER_SECTION4_END, start)
        data = (text[:start] + LEDGER_SECTION4_REPLACEMENT + text[end:]).encode("utf-8")
    for old, new, expected in REDACTIONS.get(path, []):
        text = data.decode("utf-8")
        found = text.count(old)
        if found != expected:
            raise SystemExit(f"redaction for {path} expected {expected} match(es) of {old!r}, found {found}")
        data = text.replace(old, new).encode("utf-8")
    return data


def neutralize(members: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    hits = {old: 0 for old, _ in NEUTRAL_LABELS}
    out = []
    for path, data in members:
        if Path(path).suffix in NEUTRAL_SUFFIXES:
            text = data.decode("utf-8")
            for old, new in NEUTRAL_LABELS:
                hits[old] += text.count(old)
                text = text.replace(old, new)
            data = text.encode("utf-8")
        out.append((path, data))
    missing = [old for old, n in hits.items() if n == 0]
    if missing:
        raise SystemExit(f"neutral-label rules matched nothing (sources changed?): {missing}")
    return out


def readme(followup: bool) -> bytes:
    text = README_TEMPLATE.read_text(encoding="utf-8")
    begin, end = "<!-- FOLLOWUP:BEGIN -->", "<!-- FOLLOWUP:END -->"
    if followup:
        text = text.replace(begin + "\n", "").replace(end + "\n", "")
    else:
        while begin in text:
            s = text.index(begin)
            e = text.index(end, s) + len(end) + 1
            text = text[:s] + text[e:]
    return text.encode("utf-8")


def write_zip(out: Path, members: list[tuple[str, bytes]]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name, data in sorted(members):
            info = zipfile.ZipInfo(f"supplementary/{name}", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            info.create_system = 3
            zf.writestr(info, data, compresslevel=9)
    tmp.replace(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--with-followup", action="store_true",
                    help="also pack the later scope/merge follow-up study (not part of the submission)")
    args = ap.parse_args()
    followup = args.with_followup

    paths = select(tracked_files(), followup)
    for required in [*REDACTIONS, "CLAIMS-LEDGER.md"]:
        if required not in paths:
            raise SystemExit(f"expected {required} in the archive")
    members = neutralize([(p, redact(p, (ROOT / p).read_bytes())) for p in paths])
    members.append(("README.md", readme(followup)))
    write_zip(args.out, members)

    size = args.out.stat().st_size
    digest = hashlib.sha256(args.out.read_bytes()).hexdigest()
    raw = sum(len(d) for _, d in members)
    print(f"wrote {args.out} ({len(members)} files, {raw / 1e6:.1f} MB uncompressed, "
          f"{size / 1e6:.2f} MB zipped, follow-up {'included' if followup else 'excluded'})")
    print(f"sha256 {digest}")
    if size > ZIP_LIMIT_BYTES:
        print(f"FAIL: archive exceeds the 100 MB TMLR limit ({size} bytes)")
        return 1

    failures, warnings, allowed, scanned = check_tmlr_anonymity.scan_zip(args.out)
    print(f"anonymity scan: {scanned} files, {len(failures)} identifying, "
          f"{len(allowed)} allowed, {len(set(warnings))} warning lines")
    for line in sorted(set(warnings)):
        print(f"WARN {line}")
    for line in failures:
        print(f"IDENTIFYING {line}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
