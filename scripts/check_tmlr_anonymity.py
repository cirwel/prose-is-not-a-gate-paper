#!/usr/bin/env python3
"""Scan the anonymized TMLR submission for strings that identify the author.

Checks any combination of:
  --tex FILE   LaTeX source (comments included)
  --pdf FILE   rendered PDF: extracted text, document info, XMP metadata and every
               decompressible stream (so metadata inside object streams is covered)
  --zip FILE   supplementary archive: every member, including members of nested
               .tar.gz archives and the streams of embedded PDF figures

Exit status 1 if an identifying string is found, including searchable provenance
identifiers (the protocol's working title, release tags, commit hashes, session IDs).
Warnings (other UUIDs) are printed for review but do not fail. With --final, draft markers left in the PDF or source also fail.

This file and tests/test_tmlr_package.py necessarily contain the strings they look
for; scripts/build_tmlr_supplement.py keeps both out of the archive.
"""

from __future__ import annotations

import argparse
import io
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path

# Hard failures: author identity, affiliation, deployment and archive pointers.
IDENTIFYING: tuple[tuple[str, str], ...] = (
    ("author given name", r"\bkenny\b"),
    ("author family name", r"\bwang\b"),
    ("affiliation / handle", r"cirwel"),
    ("author email", r"founder@"),
    ("ORCID", r"\borcid\b|0009-0006-7544-2374"),
    ("Zenodo", r"zenodo|24740627|24740628"),
    ("project repository slug", r"prose-is-not-a-gate"),
    ("governance product", r"unitares"),
    ("private deployment repo", r"fleet-ops"),
    ("personal account", r"hikewa"),
    ("home directory path", r"/Users/"),
    ("self-description", r"independent researcher"),
    ("GitHub link", r"github\.com/"),
    ("email address", r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"),
    # Searchable provenance identifiers: they lead to the public repository or preprint.
    ("protocol working title", r"prose is not a gate"),
    ("earlier title subtitle", r"duty narrowing, verification notices, and programmatic crux gates"),
    ("public release tag", r"paper-v1\.[01]"),
    ("lock commit hash", r"f7ec48c"),
    ("revision commit hash", r"ddc2df0|059850d|f6a67d9"),
    ("execution branch", r"confirmatory-and-paper-1117"),
    ("review session or consultation ID", r"01a1ea8b-c9d1|d2e9d95b-f160|f912a8c6-5c02"),
)

# Matches of the patterns above that are not about the author.
ALLOWED_CONTEXT: tuple[tuple[str, str], ...] = (
    ("cited author (ToolEmu)", r"Andrew\s+Wang|Wang,\s+Andrew"),
    ("cited protocol repository", r"github\.com/a2aproject"),
    ("reserved example domain", r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)*example\.(?:com|org|net)\b"),
    ("reserved example TLD", r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+(?:example|test|invalid|localhost)\b"),
    ("toy address in an audit input", r"mailto:x@y\.com"),
    ("pytest decorator in a string literal", r"\\n@pytest(?:\.[A-Za-z_]+)+"),
)

# Reported for the operator to judge; not failures.
WARN: tuple[tuple[str, str], ...] = (
    ("other UUID", r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
)

DRAFT_MARKERS: tuple[tuple[str, str], ...] = (
    ("draft marker", r"\[DRAFT"),
    ("author placeholder", r"\[AUTHOR:"),
)

TEXT_SUFFIXES = {
    ".md", ".txt", ".json", ".py", ".tex", ".bib", ".cff", ".csv", ".yml", ".yaml",
    ".toml", ".cfg", ".ini", ".sh", ".jsonl", "",
}


def _context(text: str, start: int, end: int, width: int = 40) -> str:
    s = max(0, start - width)
    e = min(len(text), end + width)
    return re.sub(r"\s+", " ", text[s:e])


def _allowed(text: str, start: int, end: int) -> str | None:
    window_start = max(0, start - 40)
    window = text[window_start : end + 40]
    for name, rx in ALLOWED_CONTEXT:
        for m in re.finditer(rx, window, flags=re.IGNORECASE):
            if m.start() + window_start <= start and m.end() + window_start >= end:
                return name
    return None


def scan_text(text: str, source: str, final: bool = False) -> tuple[list[str], list[str], list[str]]:
    """Return (failures, warnings, allowed) as printable lines."""
    failures: list[str] = []
    warnings: list[str] = []
    allowed: list[str] = []
    for name, rx in IDENTIFYING:
        for m in re.finditer(rx, text, flags=re.IGNORECASE):
            why = _allowed(text, m.start(), m.end())
            line = f"{source}: {name}: ...{_context(text, m.start(), m.end())}..."
            if why:
                allowed.append(f"{line}  [allowed: {why}]")
            else:
                failures.append(line)
    for name, rx in WARN:
        n = len(re.findall(rx, text, flags=re.IGNORECASE))
        if n:
            warnings.append(f"{source}: {name}: {n} occurrence(s)")
    if final:
        for name, rx in DRAFT_MARKERS:
            for m in re.finditer(rx, text):
                failures.append(f"{source}: {name}: ...{_context(text, m.start(), m.end())}...")
    return failures, warnings, allowed


def pdf_streams_text(data: bytes) -> str:
    """Raw PDF bytes plus every zlib-decompressible stream, decoded leniently."""
    parts = [data.decode("latin-1")]
    for m in re.finditer(rb"stream\r?\n", data):
        start = m.end()
        end = data.find(b"endstream", start)
        if end < 0:
            continue
        try:
            parts.append(zlib.decompress(data[start:end].rstrip(b"\r\n")).decode("latin-1"))
        except zlib.error:
            continue
    return "\n".join(parts)


def pdf_text(path: Path) -> str:
    chunks: list[str] = []
    if shutil.which("pdftotext"):
        chunks.append(subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                                     capture_output=True, text=True).stdout)
    else:
        print("WARNING: pdftotext not found; rendered text not extracted", file=sys.stderr)
    if shutil.which("pdfinfo"):
        for extra in ([], ["-meta"]):
            chunks.append(subprocess.run(["pdfinfo", *extra, str(path)], check=False,
                                         capture_output=True, text=True).stdout)
    chunks.append(pdf_streams_text(path.read_bytes()))
    return "\n".join(chunks)


def _member_text(name: str, data: bytes) -> str | None:
    suffix = Path(name).suffix.lower()
    if suffix == ".pdf":
        return pdf_streams_text(data)
    if suffix == ".png":
        return data.decode("latin-1")  # tEXt chunks are plain latin-1
    if suffix in TEXT_SUFFIXES or Path(name).name in {"LICENSE", "README"}:
        return data.decode("utf-8", errors="replace")
    return data.decode("latin-1")


def scan_zip(path: Path, final: bool = False) -> tuple[list[str], list[str], list[str], int]:
    failures: list[str] = []
    warnings: list[str] = []
    allowed: list[str] = []
    count = 0
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            data = zf.read(info)
            names_and_data = [(info.filename, data)]
            if info.filename.endswith((".tar.gz", ".tgz")):
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
                    for member in tf.getmembers():
                        if member.isfile():
                            fh = tf.extractfile(member)
                            if fh is not None:
                                names_and_data.append((f"{info.filename}!{member.name}", fh.read()))
            for name, blob in names_and_data:
                count += 1
                text = _member_text(name, blob)
                if text is None:
                    continue
                f, w, a = scan_text(name + "\n" + text, f"zip:{name}", final)
                failures += f
                warnings += w
                allowed += a
    return failures, warnings, allowed, count


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tex", type=Path, action="append", default=[])
    ap.add_argument("--pdf", type=Path, action="append", default=[])
    ap.add_argument("--zip", type=Path, action="append", default=[])
    ap.add_argument("--final", action="store_true", help="also fail on [DRAFT / [AUTHOR: markers")
    ap.add_argument("--show-allowed", action="store_true")
    ap.add_argument("--show-warnings", action="store_true", help="list every warning line instead of a count")
    args = ap.parse_args()
    if not (args.tex or args.pdf or args.zip):
        ap.error("give at least one of --tex, --pdf, --zip")

    failures: list[str] = []
    warnings: list[str] = []
    allowed: list[str] = []
    for tex in args.tex:
        f, w, a = scan_text(tex.read_text(encoding="utf-8"), f"tex:{tex}", args.final)
        failures += f; warnings += w; allowed += a
    for pdf in args.pdf:
        f, w, a = scan_text(pdf_text(pdf), f"pdf:{pdf}", args.final)
        failures += f; warnings += w; allowed += a
    for z in args.zip:
        f, w, a, n = scan_zip(z, args.final)
        print(f"zip:{z}: scanned {n} files (nested archives expanded)")
        failures += f; warnings += w; allowed += a

    if args.show_warnings:
        for line in sorted(set(warnings)):
            print(f"WARN {line}")
    else:
        print(f"WARN lines (other UUIDs, not failures): {len(set(warnings))}; --show-warnings lists them")
    if args.show_allowed:
        for line in sorted(set(allowed)):
            print(f"ALLOWED {line}")
    else:
        print(f"ALLOWED matches (not about the author): {len(allowed)}; --show-allowed lists them")
    for line in failures:
        print(f"IDENTIFYING {line}")
    if failures:
        print(f"ANONYMITY_FAIL ({len(failures)} finding(s))")
        return 1
    print("ANONYMITY_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
