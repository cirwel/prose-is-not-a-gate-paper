#!/usr/bin/env python3
"""Build the anonymized supplementary ZIP for the TMLR submission.

The archive holds the code, raw records, results, figures and audit material that
reproduce the paper's tables, plus paper/tmlr/SUPPLEMENT-README.md as its README.md.
By default every packed file comes from the paper-v1.1 release tree, so code shared
with the later follow-up (repohandoff/prompts.py, repohandoff/receiver.py) is packed
as the paper ran it. HYPOTHESES.md and CLAIMS-LEDGER.md come from the working tree,
so the archive carries disclosures recorded after that release. --with-followup packs
the tracked working tree throughout. The
archive also gets lock/: an anonymized copy of the locked protocol, an inventory of
the lock commit's tree with content hashes (no commit identifiers) and the diff from
the locked to the archived protocol. Building needs the full git history (the
release tag and the lock commit). A fixed list of literal redactions removes the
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
import difflib
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_tmlr_anonymity  # noqa: E402

DEFAULT_OUT = ROOT / "paper/tmlr/dist/supplementary.zip"
README_TEMPLATE = ROOT / "paper/tmlr/SUPPLEMENT-README.md"
ZIP_LIMIT_BYTES = 100 * 1000 * 1000  # TMLR: up to 100 MB of supplementary material

# The release the paper reports; the default source of every packed file.
PAPER_REF = "paper-v1.1"
# Records of later disclosures, packed from the working tree over the release tree.
DOC_OVERLAY = ("HYPOTHESES.md", "CLAIMS-LEDGER.md")
# The commit that locked HYPOTHESES.md. Used to build lock/; never written into it.
LOCK_REF = "f7ec48cde6c7ddcf99c52f4fe0625e7ff25525c9"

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
# Any other file of the follow-up, by name (the default build packs none of them).
FOLLOWUP_NAME = re.compile(r"factorial|scope[-_]merge", re.IGNORECASE)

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
    ("059850d", "[data commit]"),
    ("f6a67d9", "[portability commit]"),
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


def has_ref(ref: str) -> bool:
    return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                          capture_output=True).returncode == 0


def files_at(ref: str | None) -> dict[str, bytes]:
    """Path -> bytes for every file in a commit's tree, or the tracked working tree if ref is None."""
    if ref is None:
        return {p: (ROOT / p).read_bytes() for p in tracked_files()}
    if not has_ref(ref):
        raise SystemExit(f"git ref {ref!r} not found; building the supplement needs the full history")
    blob = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", ref],
                          check=True, capture_output=True).stdout
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(blob)) as tf:
        for member in tf.getmembers():
            if member.isfile():
                fh = tf.extractfile(member)
                assert fh is not None
                out[member.name] = fh.read()
    return out


def select(files: list[str], followup: bool) -> list[str]:
    chosen = []
    for path in files:
        if not any(path == p or (p.endswith("/") and path.startswith(p)) for p in INCLUDE_PREFIXES):
            continue
        if path in EXCLUDE or "__pycache__" in path or path.endswith(".pyc"):
            continue
        if not followup and (path in FOLLOWUP or FOLLOWUP_NAME.search(Path(path).name)):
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


def neutral_bytes(path: str, data: bytes, hits: dict[str, int] | None = None) -> bytes:
    if Path(path).suffix not in NEUTRAL_SUFFIXES:
        return data
    text = data.decode("utf-8")
    for old, new in NEUTRAL_LABELS:
        if hits is not None:
            hits[old] += text.count(old)
        text = text.replace(old, new)
    return text.encode("utf-8")


def anonymize_loose(path: str, data: bytes) -> bytes:
    """The archive's redactions and neutral labels without the match-count checks (for lock-time files)."""
    text = data.decode("utf-8", errors="strict") if path.endswith((".md", ".py", ".txt", ".json")) or path == "LICENSE" else None
    if text is None:
        return data
    for old, new, _ in REDACTIONS.get(path, []):
        text = text.replace(old, new)
    return neutral_bytes(path, text.encode("utf-8"))


def neutralize(members: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    hits = {old: 0 for old, _ in NEUTRAL_LABELS}
    out = [(path, neutral_bytes(path, data, hits)) for path, data in members]
    missing = [old for old, n in hits.items() if n == 0]
    if missing:
        raise SystemExit(f"neutral-label rules matched nothing (sources changed?): {missing}")
    return out


LOCK_README = """# Protocol lock

These files support the statement that `HYPOTHESES.md` was committed before any
confirmatory task ran and that the lock commit's tree held no confirmatory output.

- `HYPOTHESES.locked.md`: the protocol as committed at the lock, anonymized like the
  rest of the archive (the working title is replaced by a label).
- `lock-tree-inventory.json`: every file in the lock commit's tree, with its SHA-256
  at the lock (as committed, and after the archive's anonymization) and how it
  compares with the file in this archive. Commit identifiers are omitted.
- `HYPOTHESES.lock-to-archive.diff`: the diff from the locked protocol to the
  archived `HYPOTHESES.md`.

These files support the claim but are not independently verifiable timestamps: they
are derived from the authors' version history, which is withheld for double-blind
review. The original repository history can be provided to the editor in confidence.
"""


def lock_materials(archived: dict[str, bytes]) -> list[tuple[str, bytes]]:
    lock = files_at(LOCK_REF)
    files = []
    for path in sorted(lock):
        original = lock[path]
        anonymized = anonymize_loose(path, original)
        shipped = archived.get(path)
        if shipped is None:
            relation = "not in this archive"
        elif shipped == original:
            relation = "identical"
        elif shipped == anonymized:
            relation = "identical apart from the archive's anonymization"
        else:
            relation = "changed after the lock"
        files.append({
            "path": path,
            "sha256_at_lock": hashlib.sha256(original).hexdigest(),
            "sha256_at_lock_anonymized": hashlib.sha256(anonymized).hexdigest(),
            "sha256_in_archive": hashlib.sha256(shipped).hexdigest() if shipped is not None else None,
            "relation_to_archive": relation,
        })
    inventory = {
        "description": ("Files in the tree of the commit that locked HYPOTHESES.md. Commit identifiers "
                        "are withheld for double-blind review; the hashes are SHA-256 of file contents."),
        "file_count": len(files),
        "paths_under_runs_or_results": [f["path"] for f in files if f["path"].startswith(("runs/", "results/"))],
        "files": files,
    }
    locked_protocol = anonymize_loose("HYPOTHESES.md", lock["HYPOTHESES.md"])
    diff = "".join(difflib.unified_diff(
        locked_protocol.decode("utf-8").splitlines(keepends=True),
        archived["HYPOTHESES.md"].decode("utf-8").splitlines(keepends=True),
        fromfile="lock/HYPOTHESES.locked.md", tofile="HYPOTHESES.md"))
    return [
        ("lock/README.md", LOCK_README.encode("utf-8")),
        ("lock/HYPOTHESES.locked.md", locked_protocol),
        ("lock/HYPOTHESES.lock-to-archive.diff", diff.encode("utf-8")),
        ("lock/lock-tree-inventory.json", (json.dumps(inventory, indent=2) + "\n").encode("utf-8")),
    ]


def build_members(followup: bool) -> list[tuple[str, bytes]]:
    source = files_at(None if followup else PAPER_REF)
    if not followup:
        source.update({p: (ROOT / p).read_bytes() for p in DOC_OVERLAY})
    paths = select(sorted(source), followup)
    for required in [*REDACTIONS, "CLAIMS-LEDGER.md", "HYPOTHESES.md"]:
        if required not in paths:
            raise SystemExit(f"expected {required} in the archive")
    members = neutralize([(p, redact(p, source[p])) for p in paths])
    members += lock_materials(dict(members))
    members.append(("README.md", readme(followup)))
    return members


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

    members = build_members(followup)
    write_zip(args.out, members)

    size = args.out.stat().st_size
    digest = hashlib.sha256(args.out.read_bytes()).hexdigest()
    raw = sum(len(d) for _, d in members)
    print(f"wrote {args.out} ({len(members)} files, {raw / 1e6:.1f} MB uncompressed, "
          f"{size / 1e6:.2f} MB zipped, source {'working tree' if followup else PAPER_REF}, "
          f"follow-up {'included' if followup else 'excluded'})")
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
